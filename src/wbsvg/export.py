"""Writers for KiCad: die footprint, die kit, assembled board with 3D wires, bondlist, and the .wb.svg.

Follows the decided model: the die is mechanical with no copper, nets stay on the lands, one footprint per wire, and
the type library lives in the board as fields on a footprint. Every file written here says where it came from: Wire
Bond Bench, part of wirebond.svg.

    text = die_footprint_file(die, obj(step=die_step(die, 280, 25, "chip")))   # the die's .kicad_mod, model embedded
    sym = symbol_file(die)                                                        # its .kicad_sym
    r = assemble(S)               # r.files["assembly.kicad_pcb"], r.files["bond.step"], r.rows, r.notes, r.layer
    csv = bondlist(S)             # one row per wire, in bond order
    svg = wb_svg(S)               # the bond diagram, sealed

A die's artwork, die.artCanvas, is a wbsvg.raster.Raster where the bench has a canvas. The bench lets the browser
shrink it; here Raster.resized() does, so the pictures differ from the bench's in their pixels, never in where they go.
Ports app/js/export.js, all but zip: wbsvg writes folders.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import base64 as _b64
import math
import re
import sys
from array import array
from collections import Counter

from . import kicad, model as M, rules as R, seal, step as S3
from ._js import Obj, hypot, js_round, num, obj, parse_int, to_fixed, to_number, truthy
from .brand import BRAND as BR

# JavaScript's \s, for trimming and splicing a board exactly as the bench does
_WS = "\t\n\x0b\x0c\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a" \
      "\u2028\u2029\u202f\u205f\u3000\ufeff"
_S = "[\t\n\x0b\x0c\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
_DOT = "[^\n\r\u2028\u2029]"   # JavaScript's . without the s flag


def _str(v) -> str:
    "String(v)"
    if isinstance(v, str): return v
    if isinstance(v, bool): return "true" if v else "false"
    if v is None: return "undefined"
    if isinstance(v, (int, float)): return num(v)
    return str(v)


def _len(s) -> int:
    "a string's length as JavaScript counts it, in UTF-16 code units"
    s = _str(s)
    return len(s) + sum(1 for c in s if ord(c) > 0xFFFF)


def _units(s):
    b = _str(s).encode("utf-16-le", "surrogatepass")
    return memoryview(b).cast("H") if sys.byteorder == "little" else [b[i] | b[i + 1] << 8 for i in range(0, len(b), 2)]


def _fmod(a, b):
    "JavaScript's a % b: the sign of a"
    return math.fmod(a, b)


def _min(xs):
    "Math.min(...xs)"
    xs = list(xs)
    if not xs: return math.inf
    if any(x != x for x in xs): return math.nan
    return min(xs)


def _max(xs):
    "Math.max(...xs)"
    xs = list(xs)
    if not xs: return -math.inf
    if any(x != x for x in xs): return math.nan
    return max(xs)


def q(s) -> str:
    return '"' + _str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def n(v) -> str:
    s = to_fixed(to_number(v), 6)
    s = re.sub(r"0+\Z", "", s)
    s = re.sub(r"\.\Z", "", s)
    return "0" if s == "-0" or s == "" else s


def fnv(s, seed) -> int:
    h = seed & 0xFFFFFFFF
    for c in _units(s):
        h = ((h ^ c) * 16777619) & 0xFFFFFFFF
    return h


def uuid(key) -> str:
    "Same names give the same uuids, so re-exporting doesn't churn a board in version control."
    hx = "".join(format(fnv("wbx/" + _str(key), s), "08x") for s in (0x811c9dc5, 0x1234567, 0x9e3779b9, 0xdeadbeef))
    return f"{hx[0:8]}-{hx[8:12]}-4{hx[13:16]}-8{hx[17:20]}-{hx[20:32]}"


def safe(s) -> str:
    return re.sub(r"[^\w.+-]+", "_", _str(s), flags=re.A) or "die"


def uu(k) -> str:
    return f"(uuid {q(uuid(k))})"


# Provenance, carried by every footprint written here: a hidden field KiCad lists in the footprint's properties and a
# line in its description. Nothing visible is drawn on the board.
def made_with(owner, layer) -> str:
    return hidden_prop(owner, "wb_made_with", BR.credit, layer)


def descr_of(s) -> str:
    return f"(descr {q((_str(s) + ' ' if truthy(s) else '') + BR.credit + '.')})"


def hidden_prop(owner, key, val, layer) -> str:
    return (f"\t\t(property {q(key)} {q(val)} (at 0 0 0) (layer {q(layer)}) (hide yes) {uu(_str(owner) + '/p/' + _str(key))} "
            f"(effects (font (size 0.1 0.1) (thickness 0.01))))")


def shrink(canvas, max_px):
    "KiCad sizes a reference image at 300 pixels per inch times its scale."
    s = min(1, max_px / max(canvas.width, canvas.height))
    return canvas.resized(max(1, int(js_round(canvas.width * s))), max(1, int(js_round(canvas.height * s))))


def art_for_kicad(canvas, max_px):
    if not canvas: return None
    c = shrink(canvas, max_px)
    b64 = _b64.b64encode(c.png()).decode("ascii")
    lines = [q(b64[i:i + 76]) for i in range(0, len(b64), 76)]
    return obj(lines=lines, px=c.width)


def die_items(die, key, angle, art, origin=None, courtyard=True):
    o = []
    o.append(f"\t\t(fp_rect (start {n(die.x0)} {n(die.y0)}) (end {n(die.x1)} {n(die.y1)}) (stroke (width 0.02) (type solid)) (fill no) (layer \"F.Fab\") {uu(key + '/o')})")
    if courtyard: o.append(f"\t\t(fp_rect (start {n(die.x0)} {n(die.y0)}) (end {n(die.x1)} {n(die.y1)}) (stroke (width 0.02) (type solid)) (fill no) (layer \"F.CrtYd\") {uu(key + '/c')})")
    for p in die.pads:
        x0, y0 = p.x - p.w / 2, p.y - p.h / 2
        o.append(f"\t\t(fp_rect (start {n(x0)} {n(y0)}) (end {n(x0 + p.w)} {n(y0 + p.h)}) (stroke (width 0.001) (type solid)) (fill yes) (layer \"F.Fab\") {uu(key + '/p' + _str(p.num))})")
        # KiCad blanks the number of a pad with no copper when it loads one, so numbers and names live in Fab text over the pad.
        size = max(0.01, min(p.w, p.h) * 0.22)
        label = _str(p.num) + (" " + re.sub(r"\s+", "_", _str(p.net)) if truthy(p.net) else "")
        o.append(f"\t\t(fp_text user {q(label)} (at {n(p.x)} {n(p.y)} {n(angle)}) (layer \"F.Fab\") {uu(key + '/t' + _str(p.num))} (effects (font (size {n(size)} {n(size)}) (thickness {n(size / 8)}))))")
    if art:
        scale = (die.x1 - die.x0) / (art.px * 25.4 / 300)
        # Unlike every other footprint item, KiCad reads an image's position in board coordinates, not relative to the footprint.
        ax = (die.x0 + die.x1) / 2 + (origin[0] if origin else 0)
        ay = (die.y0 + die.y1) / 2 + (origin[1] if origin else 0)
        data = "\n\t\t\t\t".join(art.lines)
        o.append(f"\t\t(image (at {n(ax)} {n(ay)}) (layer \"F.Fab\") (scale {to_fixed(scale, 6)}) {uu(key + '/img')}\n\t\t\t(data {data})\n\t\t)")
    return o


def die_footprint_file(die, opts=None) -> str:
    opts = opts or obj()
    name = safe(opts.name if truthy(opts.name) else die.name)
    art = None if opts.art is False else art_for_kicad(die.artCanvas, opts.artPx if truthy(opts.artPx) else 1024)
    descr = (f"Die stand-in from {die.fileName if truthy(die.fileName) else 'a GDS'}. Mechanical only, no copper: bond lands live on the board."
             if die.source == "gds" else "Die footprint, rewritten as mechanical only.")
    out = [f"(footprint {q(name)}", "\t(version 20260206)", f"\t(generator {q(BR.generator)})", '\t(generator_version "10.0")', '\t(layer "F.Cu")', f"\t{descr_of(descr)}", f"\t(tags {q('bare_die wire_bond ' + BR.name)})",
           f"\t(property \"Reference\" \"D\" (at 0 {n(die.y0 - 0.3)} 0) (layer \"F.Fab\") {uu(name + '/r')} (effects (font (size 0.3 0.3) (thickness 0.05))))",
           f"\t(property \"Value\" {q(name)} (at 0 {n(die.y1 + 0.3)} 0) (layer \"F.Fab\") {uu(name + '/v')} (effects (font (size 0.3 0.3) (thickness 0.05))))",
           hidden_prop(name, "wb_kind", "die", "F.Fab"),
           made_with(name, "F.Fab"),
           "\t(attr board_only exclude_from_pos_files exclude_from_bom)",
           *die_items(die, name, 0, art)]
    # A library footprint carries its own model: the file is embedded in it, data and all.
    if truthy(opts.step):
        e = S3.embed(name + ".step", opts.step)
        out += [f"\t(embedded_files\n{S3.file_entry(e, 'model', chr(9) * 2)}\n\t)",
                f"\t(model \"kicad-embed://{e.name}\" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))"]
    out.append(")")
    return "\n".join(out) + "\n"


# ---- 3D: one STEP ----
# The die, its attach layer, its pads and every wire go in one STEP, as named, coloured solids, in millimetres with z up
# from the board's top. KiCad shows it, its own STEP export passes it on, and mechanical CAD opens it. Change anything
# and the export writes it again.
BOND_STEP = "wbsvg_bond.step"   # its name inside a board, so a later export finds and replaces it
ATTACH_RGB, DIE_RGB, PAD_RGB = [0.35, 0.35, 0.37], [0.20, 0.22, 0.27], [0.86, 0.86, 0.80]


def hex_to_rgb(hx):
    m = re.fullmatch(f"#({_DOT}{_DOT})({_DOT}{_DOT})({_DOT}{_DOT})", _str(hx))
    return [parse_int(v, 16) / 255 for v in m.groups()] if m else [0.9, 0.72, 0.25]


def _area(quad):
    s = 0
    for i, p in enumerate(quad):
        r = quad[(i + 1) % 4]
        s += p[0] * r[1] - r[0] * p[1]
    return s


def prism(w, name, rgb, quad, z0, z1):
    "A block standing on a four-cornered outline in the model's plane, from z0 to z1 in mm."
    ccw = quad if _area(quad) > 0 else quad[::-1]
    w.hexa(name, rgb, [[p[0], p[1], z0] for p in ccw] + [[p[0], p[1], z1] for p in ccw])


# ---- the artwork on the 3D die ----
# STEP has no pictures, so the die's top face is split into faces of two colours. The commonest colour in the picture is
# the die's, the commonest one clearly different from it is the accent, and every pixel that isn't the die's colour
# counts as accent. The picture is read at up to ART_PX on its long side, and coarser when its outlines would need more
# than ART_POINTS points, which keeps the model quick for KiCad to load. Both are worked out once per picture.
ART_PX, ART_POINTS = 1024, 20000


def to_hex(c):
    return "#" + "".join(format(int(js_round(v)), "02x") for v in c)


def dist2(a, b):
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2


# The bench keeps these in WeakMaps on the canvas; a Raster can't be weakly referenced, so they hold it, by identity.
_colour_cache: dict = {}
_outline_cache: dict = {}


def _cached(cache, canvas):
    hit = cache.get(id(canvas))
    return hit if hit and hit[0] is canvas else None


def each_band(canvas, fn):
    """The picture's pixels, a band of rows at a time, as fn(rgba, r0, rows). The bench copies each band to a canvas of
    its own to read it; a Raster's rows are read as they are."""
    band = 256
    for r0 in range(0, canvas.height, band):
        rows = min(band, canvas.height - r0)
        fn(canvas.rows(r0, rows), r0, rows)


def art_colours(canvas):
    "The two colours, as 0 to 255, or None for a picture of one colour."
    if not canvas or not canvas.width or not canvas.height: return None
    hit = _cached(_colour_cache, canvas)
    if hit: return hit[1]
    W = canvas.width
    step = max(1, math.ceil(math.sqrt(W * canvas.height / 1e6)))
    count = Counter()   # keeps first-seen order, as the bench's Map does

    def band(d, r0, rows):
        for r in range((step - r0 % step) % step, rows, step):
            row = d[r * W * 4:(r + 1) * W * 4]
            count.update(zip(row[0::4 * step], row[1::4 * step], row[2::4 * step]))

    each_band(canvas, band)
    order = [list(k) for k, _ in sorted(count.items(), key=lambda e: -e[1])]
    base = order[0]
    accent = next((c for c in order if dist2(c, base) > 40 * 40), None)
    out = obj(base=base, accent=accent) if accent else None
    _colour_cache[id(canvas)] = (canvas, out)
    return out


def art_outlines(canvas):
    "The picture's outlines in two colours: {cols, out, f} with f picture pixels to an outline pixel, or {tooDetailed}."
    hit = _cached(_outline_cache, canvas)
    if hit: return hit[1]
    cols = art_colours(canvas)
    res = None
    if cols:
        # Accent coverage on a grid of f by f pixel cells. A pixel is base if it is near the base colour, a quarter of the way to the accent.
        PW, PH = canvas.width, canvas.height
        f0 = max(1, math.ceil(max(PW, PH) / ART_PX))
        cw, ch = math.ceil(PW / f0), math.ceil(PH / f0)
        hits = [0] * (cw * ch)
        # every pixel counts towards its cell's total, so the totals are the cells' sizes
        col_n = [min(f0, PW - c * f0) for c in range(cw)]
        total = [min(f0, PH - r * f0) * col_n[c] for r in range(ch) for c in range(cw)]
        near = max(12 * 12, dist2(cols.base, cols.accent) / 16)
        b = cols.base
        hit_px, seen = set(), set()
        little = sys.byteorder == "little"

        def band(d, r0, rows):
            px = d.cast("I") if d.itemsize == 1 and array("I").itemsize == 4 else array("L", bytes(d))
            for r in range(rows):
                vals = px[r * PW:(r + 1) * PW].tolist()
                for v in set(vals) - seen:
                    seen.add(v)
                    c = v.to_bytes(4, "little" if little else "big")
                    if (c[0] - b[0]) ** 2 + (c[1] - b[1]) ** 2 + (c[2] - b[2]) ** 2 > near: hit_px.add(v)
                row_hits = bytes(map(hit_px.__contains__, vals))
                row = ((r0 + r) // f0) * cw
                cells = list(row_hits) if f0 == 1 else [sum(row_hits[i:i + f0]) for i in range(0, PW, f0)]
                hits[row:row + cw] = map(int.__add__, hits[row:row + cw], cells)

        each_band(canvas, band)
        # A cell of k by k grid cells is accent when at least half its pixels are.
        k = 1
        while k <= 4 and not res:
            w, h = math.ceil(cw / k), math.ceil(ch / k)
            if k == 1:
                mask = bytes(1 if 2 * a >= t and t > 0 else 0 for a, t in zip(hits, total))
            else:
                mask = bytearray(w * h)
                for r in range(h):
                    for c in range(w):
                        a = t = 0
                        for y in range(r * k, min(ch, r * k + k)):
                            for x in range(c * k, min(cw, c * k + k)):
                                a += hits[y * cw + x]; t += total[y * cw + x]
                        mask[r * w + c] = 1 if 2 * a >= t and t > 0 else 0
            # outlines with more points than that are no use, so it stops once it's past them: as export.js decides
            out = S3.outlines(mask, w, h, obj(maxVerts=ART_POINTS))
            if out.verts <= ART_POINTS: res = obj(cols=cols, out=out, f=f0 * k)
            k *= 2
        if not res: res = obj(cols=cols, tooDetailed=True)
    _outline_cache[id(canvas)] = (canvas, res)
    return res


_HEX6 = re.compile(r"#[0-9a-f]{6}\Z", re.I)


def die_art(die, opt=None):
    """What the 3D die gets from its picture under the die's 3D settings ({on, base, accent}, colours as #rrggbb or
    empty for the picture's own): None for a plain die, or the outlines and two colours as 0 to 1."""
    if not die.artCanvas or (opt and opt.on is False): return None
    a = art_outlines(die.artCanvas)
    if not a or a.tooDetailed: return a

    def pick(v, auto):
        return hex_to_rgb(v) if _HEX6.match(v if truthy(v) else "") else [x / 255 for x in auto]

    return obj(out=a.out, f=a.f, PW=die.artCanvas.width, PH=die.artCanvas.height,
               base=pick(opt.base if opt else None, a.cols.base), accent=pick(opt.accent if opt else None, a.cols.accent))


def art_auto_colours(canvas):
    "The colours the 3D die would take from a picture, as #rrggbb, for the panel."
    c = art_colours(canvas)
    return c and obj(base=to_hex(c.base), accent=to_hex(c.accent))


def die_solids(w, label, die, thick, attach, base, to, art):
    """A die as solids. Heights are um above the board, base being where its attach layer starts. `to` takes a point in
    the die's own millimetres, y down as in its footprint, to the model's x and y. art is die_art's, or None for a plain die."""
    def rect(x0, y0, x1, y1): return [to(p[0], p[1]) for p in ([x0, y0], [x1, y0], [x1, y1], [x0, y1])]
    def z(um): return um / 1000
    zTop = base + attach + thick
    label = _str(label)
    if attach > 0: prism(w, label + " attach", ATTACH_RGB, rect(die.x0 - 0.01, die.y0 - 0.01, die.x1 + 0.01, die.y1 + 0.01), z(base), z(base + attach))
    if art and art.out:
        # The picture covers the die's outline. An outline point is a pixel corner, f picture pixels to one.
        sx, sy = (die.x1 - die.x0) / art.PW, (die.y1 - die.y0) / art.PH

        def at(p): return to(die.x0 + min(p[0] * art.f, art.PW) * sx, die.y0 + min(p[1] * art.f, art.PH) * sy)

        quad = rect(die.x0, die.y0, die.x1, die.y1)
        loops = [[at(p) for p in L] for L in art.out.loops]
        # Seen from above, the outline and each accent area must run anticlockwise. Going from y down to y up turns them
        # round; if `to` doesn't, turn them here.
        if _area(quad) < 0:
            quad = quad[::-1]
            loops = [L[::-1] for L in loops]
        w.painted(label + " die", art.base, art.accent, quad, z(base + attach), z(zTop), loops, art.out.faces)
    else: prism(w, label + " die", DIE_RGB, rect(die.x0, die.y0, die.x1, die.y1), z(base + attach), z(zTop))
    # Pads stand a micrometre proud, and start just below the top, so no two faces lie in one plane.
    for p in die.pads:
        prism(w, f"{label} pad {_str(p.num)}", PAD_RGB, rect(p.x - p.w / 2, p.y - p.h / 2, p.x + p.w / 2, p.y + p.h / 2), z(zTop - 0.5), z(zTop + 1))


def die_step(die, thick, attach, name, art3d=None) -> str:
    "A die on its own, for the die kit: its footprint's origin, sitting on the board. art3d is the die's 3D settings."
    w = S3.writer()
    art = die_art(die, art3d)
    die_solids(w, name, die, thick, attach, 0, lambda x, y: [x, -y], art if art and art.out else None)
    return w.text(name)


# ---- schematic symbol ----
_POWER = re.compile(r"(D?VDD|D?VSS|GND)\Z", re.I)


def symbol_file(die) -> str:
    name, P = safe(die.name), 2.54
    groups = {"L": [], "B": [], "R": [], "T": []}
    for p in die.pads: groups[p.side].append(p)

    def pin(p): return re.sub(r"\s+", "_", _str(p.net if truthy(p.net) else "P" + _str(p.num)))

    longest = max([1] + [_len(pin(p)) for p in die.pads])

    def half(c): return js_round((c * P / 2 + longest * 0.85 + 2.54) / 2.54) * 2.54

    hw, hh = half(max(len(groups["B"]), len(groups["T"]))), half(max(len(groups["L"]), len(groups["R"])))
    pins = []
    for k in "LBRT":
        g = groups[k]
        N = len(g)
        for j, p in enumerate(g):
            off = js_round((j - (N - 1) / 2) * 2) / 2 * P
            x, y, a = ((-hw - 2.54, -off, 0) if k == "L" else (off, -hh - 2.54, 90) if k == "B"
                       else (hw + 2.54, off, 180) if k == "R" else (-off, hh + 2.54, 270))
            type_ = "power_in" if _POWER.match(pin(p)) else "bidirectional"
            pins.append(f"\t\t\t(pin {type_} line (at {n(x)} {n(y)} {a}) (length 2.54) (name {q(pin(p))} (effects (font (size 1 1)))) (number {q(p.num)} (effects (font (size 1 1)))))")
    pins_s = "\n".join(pins)
    return f"""(kicad_symbol_lib
\t(version 20241209)
\t(generator {q(BR.generator)})
\t(symbol {q(name)} (pin_names (offset 0.5)) (exclude_from_sim no) (in_bom yes) (on_board yes)
\t\t(property "Reference" "U" (at {n(-hw)} {n(hh + 1.5)} 0) (effects (font (size 1.27 1.27)) (justify left)))
\t\t(property "Value" {q(name)} (at {n(hw)} {n(hh + 1.5)} 0) (effects (font (size 1.27 1.27)) (justify right)))
\t\t(property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
\t\t(property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
\t\t(property "Description" {q(f'Bare die {name}, {len(die.pads)} pads, for wire bonding. {BR.credit}.')} (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
\t\t(property "ki_keywords" {q('bare die wire bond ' + BR.name)} (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
\t\t(symbol {q(name + '_0_1')} (rectangle (start {n(-hw)} {n(hh)}) (end {n(hw)} {n(-hh)}) (stroke (width 0.254) (type default)) (fill (type background))))
\t\t(symbol {q(name + '_1_1')}
{pins_s}
\t\t)
\t)
)
"""


# ---- assembled board ----
_STR_BODY = re.compile(r'(?:[^"\\]|\\[\s\S])*')
_SPECIAL = re.compile(r'["|()]')


def top_level(text):
    "Where each child of the outermost list starts and ends, skipping quoted strings and |base64| data."
    out = []
    depth, start, i, N = 0, -1, 0, len(text)
    while True:
        m = _SPECIAL.search(text, i)
        if not m: break
        i = m.start()
        c = text[i]
        if c == '"':
            j = _STR_BODY.match(text, i + 1).end()
            i = j if j < N and text[j] == '"' else N
        elif c == "|":
            j = text.find("|", i + 1)
            i = N if j < 0 else j
        elif c == "(":
            depth += 1
            if depth == 2: start = i
        else:
            if depth == 2: out.append([start, i + 1])
            depth -= 1
        i += 1
    return out


LAYER_IDS = {"User.1": 39, "User.2": 41, "User.3": 43, "User.4": 45, "User.5": 47, "User.6": 49, "User.7": 51, "User.8": 53, "User.9": 55}


def pick_wire_layer(text, board):
    def used_in(name): return re.search(r"\(layer" + _S + r'+"' + name.replace(".", "\\.", 1) + r'"\)', text) is not None
    def in_table(name): return any(l.name == name for l in board.layers)
    for name in LAYER_IDS:
        if not used_in(name): return obj(name=name, inTable=in_table(name))
    return obj(name="User.9", inTable=in_table("User.9"))


BLANK_LAYERS = [[0, "F.Cu", "signal"], [2, "B.Cu", "signal"], [9, "F.Adhes", "user", "F.Adhesive"], [11, "B.Adhes", "user", "B.Adhesive"], [13, "F.Paste", "user"], [15, "B.Paste", "user"], [5, "F.SilkS", "user", "F.Silkscreen"], [7, "B.SilkS", "user", "B.Silkscreen"], [1, "F.Mask", "user"], [3, "B.Mask", "user"], [17, "Dwgs.User", "user", "User.Drawings"], [19, "Cmts.User", "user", "User.Comments"], [21, "Eco1.User", "user", "User.Eco1"], [23, "Eco2.User", "user", "User.Eco2"], [25, "Edge.Cuts", "user"], [27, "Margin", "user"], [31, "F.CrtYd", "user", "F.Courtyard"], [29, "B.CrtYd", "user", "B.Courtyard"], [35, "F.Fab", "user"], [33, "B.Fab", "user"]]


def board_from_footprint(S, ox, oy) -> str:
    "A .kicad_mod substrate needs a board around it. It sits at (ox, oy) on the sheet with a plain outline."
    src = S.substrate.text
    fp = S.substrate.board.fps[0]
    body = src[src.find("("):src.rfind(")")]
    with_at = re.sub(r"\(layer" + _S + r'+"[^"]*"\)', lambda m: f"{m[0]}\n\t(at {n(ox)} {n(oy)})", body, count=1)
    with_at = re.sub(r"\(version" + _S + r"+[^" + _S[1:-1] + r"]+\)" + _S + "*", "", with_at, count=1)
    with_at = re.sub(r"\(generator" + _S + r'+"[^"]*"\)' + _S + "*", "", with_at, count=1)
    with_at = re.sub(r"\(generator_version" + _S + r'+"[^"]*"\)' + _S + "*", "", with_at, count=1)
    X, Y = [], []
    for p in fp.pads:
        X += [p.x - p.w, p.x + p.w]
        Y += [p.y - p.h, p.y + p.h]
    for d in M.placed_dies(S):
        for x, y in M.die_corners(d):
            X.append(x); Y.append(y)
    x0, x1, y0, y1 = _min(X) - 1, _max(X) + 1, _min(Y) - 1, _max(Y) + 1
    rows = "\n".join(f"\t\t({r[0]} {q(r[1])} {r[2]}{' ' + q(r[3]) if len(r) > 3 else ''})" for r in BLANK_LAYERS)
    return (f"(kicad_pcb\n\t(version 20260206)\n\t(generator {q(BR.generator)})\n\t(generator_version \"10.0\")\n\t(general\n\t\t(thickness 0.8)\n\t\t(legacy_teardrops no)\n\t)\n\t(paper \"A4\")\n\t(layers\n{rows}\n\t)\n\t(setup\n\t\t(pad_to_mask_clearance 0)\n\t)\n{with_at})\n"
            f"\t(gr_rect (start {n(x0 + ox)} {n(y0 + oy)}) (end {n(x1 + ox)} {n(y1 + oy)}) (stroke (width 0.05) (type solid)) (fill no) (layer \"Edge.Cuts\") {uu('edge')})\n\t(embedded_fonts no)\n)\n")


def _rtrim(s): return s.rstrip(_WS)
def _ltrim(s): return s.lstrip(_WS)


def _pad2(i): return str(i).rjust(2, "0")


_EXT = re.compile(r"(\.wb)?\.[^.]+\Z", re.I)
_EMBEDDED = re.compile(r"\(embedded_files\b")
_FONTS = re.compile(r"\(embedded_fonts" + _S + r"+[A-Za-z0-9_]+\)" + _S + r"*\Z")
_LAYERS = re.compile(r"\(layers\b")


def assemble(S, opts=None) -> Obj:
    opts = opts or obj()
    sub, files, notes = S.substrate, obj(), []
    from_mod = sub.board.kind == "footprint"
    ox = oy = 100 if from_mod else 0
    text = board_from_footprint(S, ox, oy) if from_mod else sub.text
    removed = 0
    if not from_mod:
        # Regenerating replaces what an earlier run wrote, and a die or wire that came in with the board.
        gen = sorted((f for f in sub.board.fps if f.wbKind in ("die", "wire", "type_library")), key=lambda f: -f.s)
        for f in gen:
            text = _rtrim(text[:f.s]) + "\n\t" + _ltrim(text[f.e:])
            removed += 1
    layer = pick_wire_layer(text, sub.board)
    if from_mod or not layer.inTable:
        # KiCad won't load a board whose layer table doesn't start with F.Cu, so a new row goes last
        m = _LAYERS.search(text)
        end, depth = (m.start() if m else 0), 0
        while end < len(text):
            if text[end] == "(": depth += 1
            elif text[end] == ")":
                depth -= 1
                if depth == 0: break
            end += 1
        text = _rtrim(text[:end]) + f"\n\t\t({LAYER_IDS[layer.name]} {q(layer.name)} user \"Wirebond\")\n\t" + text[end:]
    ring = sub.selectedRef if truthy(sub.selectedRef) else "L"
    fps, attr = [], "(attr board_only exclude_from_pos_files exclude_from_bom)"
    # Wires and the type library take no space on the board, so they have no courtyard, and say so: a board whose rules
    # make a missing courtyard an error, as the wafer.space COB boards do, would otherwise flag every wire.
    bare = "(attr board_only exclude_from_pos_files exclude_from_bom allow_missing_courtyard)"
    # One footprint per die, named by its reference, which is what the wires call it. The first keeps the keys a single
    # die always had, so a one-die board writes the same bytes as before. A die off the board says what it sits on. A die
    # on another die takes no board space of its own, so it has no courtyard: the one under it already holds that space.
    dies = M.placed_dies(S)
    first = dies[0]
    # The one STEP holds everything and hangs on the first die's footprint, so it is drawn in that footprint's frame:
    # x along the footprint, y up (the footprint's y negated), turned with it.
    w3 = S3.writer()

    def to_model(bx, by):
        x, y = M.board_to_die(first.place, bx, by)
        return [x, -y]

    STEP_HERE = "\u0000step\u0000"
    for d in dies:
        die, P = d.die, d.place
        key = "die" if d is first else "die/" + _str(d.id)
        name = safe(die.name)
        art = art_for_kicad(die.artCanvas, opts.artPx if truthy(opts.artPx) else 1024)
        rot_art = bool(art) and abs(_fmod(P.rot, 360)) > 1e-6
        who = _str(d.id) + " " if len(dies) > 1 else ""
        if rot_art: notes.append(f"The {who}die artwork was left out of the board because the die is rotated. KiCad doesn't turn a footprint's image with it.")
        y = die.y0 - 0.3
        sup = M.die_support(S, d)
        on = sup.id if sup else "custom" if P.on == "custom" else "board"
        stack = ("" if on == "board" else f"{hidden_prop(key, 'wb_sits_on', on, 'F.Fab')}\n{hidden_prop(key, 'wb_bottom_um', float(to_fixed(M.die_bottom(S, d), 3)), 'F.Fab')}\n") \
            + (f"{hidden_prop(key, 'wb_position_tol_um', M.tol_of(d), 'F.Fab')}\n" if truthy(M.tol_of(d)) else "")
        items = "\n".join(die_items(die, key, P.rot, None if rot_art else art, [P.x + ox, P.y + oy], not sup))
        fps.append(f"""\t(footprint {q(name)}
\t\t(layer "F.Cu") {uu(key)} (at {n(P.x + ox)} {n(P.y + oy)} {n(P.rot)})
\t\t{descr_of(f'Die {_str(d.id)}, placed and bonded.')}
\t\t(property "Reference" {q(d.id)} (at 0 {n(y)} {n(P.rot)}) (layer "F.Fab") {uu(key + '/r')} (effects (font (size 0.3 0.3) (thickness 0.05))))
\t\t(property "Value" {q(name)} (at 0 {n(die.y1 + 0.3)} {n(P.rot)}) (layer "F.Fab") {uu(key + '/v')} (effects (font (size 0.3 0.3) (thickness 0.05))))
{hidden_prop(key, 'wb_kind', 'die', 'F.Fab')}
{hidden_prop(key, 'wb_thickness_um', P.thick, 'F.Fab')}
{hidden_prop(key, 'wb_attach_um', P.attach, 'F.Fab')}
{made_with(key, 'F.Fab')}
{stack}\t\t{bare if sup else attr}
{items}{chr(10) + STEP_HERE if d is first else ''}
\t)""")
        base, art3d = M.die_base(S, d), die_art(die, d.art3d)
        if art3d and art3d.tooDetailed: notes.append(f"The {who}die artwork is too detailed to paint on the 3D die, so that die is plain in the STEP.")
        die_solids(w3, d.id, die, P.thick, M.die_bottom(S, d) - base, base,
                   lambda x, y, P=P: to_model(*M.die_to_board(P, x, y)), art3d if art3d and art3d.out else None)
    rows = []
    for i, w in enumerate(S.wires):
        e = M.wire_ends(S, w)
        if not e: continue
        prof = M.wire_profile(S, w, e)
        T, wn = prof.type, "W" + _pad2(i + 1)
        L = e.len if truthy(e.len) else 1
        ux, uy = (e.b[0] - e.a[0]) / L, (e.b[1] - e.a[1]) / L
        # The curve runs from the die pad, in um along the span and up. A reverse loop is drawn from the land, so it is
        # mirrored along the span. A generic or undefined wire has no loop to model, so its curve is the shared stand-in
        # path, as a tube of nominal size: something to see, not a wire size.
        path = []
        for p in prof.curve:
            s = (prof.span - p[0] if prof.reverse else p[0]) / 1000
            path.append([*to_model(e.a[0] + ux * s, e.a[1] + uy * s), p[1] / 1000])
        w3.tube(wn, hex_to_rgb(T.colour), path, (M.CHOICE_TUBE_UM if prof.choice else T.d) / 1000)
        # A wire between two die names the far pad as "die.pad" and says so in wb_to_kind, which a wire to a land doesn't carry.
        far = e.land.net if e.land else e.toPad.net
        net = far if truthy(far) else e.pad.net if truthy(e.pad.net) else ""
        if not e.land: to = _str(e.toDie.id) + "." + _str(e.toPad.num)
        elif "." in _str(e.land.id): to = e.land.id
        else: to = f"{_str(e.land.ref if truthy(e.land.ref) else ring)}.{_str(e.land.id)}"
        to_kind = "" if e.land else f"\n{hidden_prop(wn, 'wb_to_kind', 'die', layer.name)}"
        owner = wn
        fps.append(f"""\t(footprint "wbsvg_wire"
\t\t(layer "F.Cu") {uu(owner)} (at {n(e.a[0] + ox)} {n(e.a[1] + oy)})
\t\t{descr_of('Bond wire.')}
\t\t(property "Reference" {q(wn)} (at 0 -0.1 0) (layer {q(layer.name)}) (hide yes) {uu(owner + '/r')} (effects (font (size 0.1 0.1) (thickness 0.01))))
\t\t(property "Value" {q(T.name)} (at 0 0.1 0) (layer {q(layer.name)}) (hide yes) {uu(owner + '/v')} (effects (font (size 0.1 0.1) (thickness 0.01))))
{hidden_prop(owner, 'wb_kind', 'wire', layer.name)}
{hidden_prop(owner, 'wb_from', _str(e.die.id) + '.' + _str(e.pad.num), layer.name)}
{hidden_prop(owner, 'wb_to', to, layer.name)}{to_kind}
{hidden_prop(owner, 'wb_type', T.name, layer.name)}
{hidden_prop(owner, 'wb_net', net, layer.name)}
{hidden_prop(owner, 'wb_seq', i + 1, layer.name)}
\t\t{bare}
\t\t(fp_line (start 0 0) (end {n(e.b[0] - e.a[0])} {n(e.b[1] - e.a[1])}) (stroke (width {n(T.d / 1000)}) (type {'dash' if prof.dashed else 'solid'})) (layer {q(layer.name)}) {uu(owner + '/l')})
\t)""")
        rows.append(obj(wn=wn, w=w, e=e, prof=prof, net=net, to=to, seq=i + 1))
    # Generic and undefined have no spec to list, so each field is plain words, and only when a wire uses that type.
    used_types = [t for t in S.types if not M.is_bonder_choice(t)]
    stand = f"the 3D model is a {num(M.CHOICE_TUBE_UM)} um visual stand-in, not a wire size or loop"
    choice_fields = []
    if any(truthy(r.prof.generic) for r in rows): choice_fields.append(hidden_prop("wblib", "wb_type_" + M.GENERIC, f"generic: bonder's choice, chosen on purpose; the wire and loop are picked at the machine; {stand}", layer.name))
    if any(truthy(r.prof.dashed) for r in rows): choice_fields.append(hidden_prop("wblib", "wb_type_" + M.UNDEFINED, f"not specified: no wire or loop given; {stand}", layer.name))
    fields = [hidden_prop("wblib", "wb_type_" + _str(t.name), f"{_str(t.style)} {_str(t.material)} {_str(t.d)} {_str(t.dir)} {_str(t.moves)}", layer.name) for t in used_types] + choice_fields
    # Which of the substrate's copper marks are fiducials. The marks stay where they are, in its footprint; this only says how each is used.
    fields += [hidden_prop("wblib", "wb_fiducial_" + _str(m.id), m.role, layer.name) for m in (S.marks or [])]
    # And, once a die has a placement tolerance, which of them are datums B and C.
    if truthy(M.any_tol(S)): fields += [hidden_prop("wblib", "wb_datum_" + _str(m.id), m.datum, layer.name) for m in M.datum_marks(S)]
    fields_s = "\n".join(fields)
    fps.append(f"""\t(footprint "wbsvg_wire_types"
\t\t(layer "F.Cu") {uu('wblib')} (at {n(first.place.x + ox)} {n(first.place.y + oy)})
\t\t{descr_of('The wire types the bond wires on this board use.')}
\t\t(property "Reference" "WBLIB" (at 0 -0.1 0) (layer {q(layer.name)}) (hide yes) {uu('wblib/r')} (effects (font (size 0.1 0.1) (thickness 0.01))))
\t\t(property "Value" "wire types" (at 0 0.1 0) (layer {q(layer.name)}) (hide yes) {uu('wblib/v')} (effects (font (size 0.1 0.1) (thickness 0.01))))
{hidden_prop('wblib', 'wb_kind', 'type_library', layer.name)}
{made_with('wblib', layer.name)}
{fields_s}
\t\t{bare}
\t)""")
    # The STEP goes in the board. Whatever else the board embeds is kept; an earlier export's STEP is replaced.
    step = w3.text(safe(_EXT.sub("", sub.fileName, count=1)) + "_bond")
    emb = S3.embed(BOND_STEP, step)
    kept = []
    blocks = [se for se in top_level(text) if _EMBEDDED.match(text[se[0]:se[0] + 16])]
    for s, e in reversed(blocks):
        block = text[s:e]
        for fs, fe in top_level(block):
            f = block[fs:fe]
            if f'(name "{BOND_STEP}")' not in f: kept.insert(0, f)
        text = _rtrim(text[:s]) + "\n\t" + _ltrim(text[e:])
    k = _rtrim(text).rfind(")")
    # keep the board's closing embedded_fonts token last, where KiCad writes it, with the embedded files after it
    m = _FONTS.search(text[:k])
    at = m.start() if m else k
    model = f"{S3.file_ref(emb, 'model', chr(9) * 2)}\n\t\t(model \"kicad-embed://{BOND_STEP}\" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))"
    text = _rtrim(text[:at]) + "\n" + "\n".join(fps).replace(STEP_HERE, model, 1) + "\n\t" + text[at:]
    k2 = _rtrim(text).rfind(")")
    entries = "\n".join(["\t\t" + f for f in kept] + [S3.file_entry(emb, "model", "\t\t")])
    text = _rtrim(text[:k2]) + f"\n\t(embedded_files\n{entries}\n\t)\n" + text[k2:]
    files["assembly.kicad_pcb"] = text
    files["bond.step"] = step
    return obj(files=files, notes=notes, rows=rows, layer=layer.name, removed=removed, ox=ox, oy=oy)


def _csv(v):
    s = _str(v)
    return '"' + s.replace('"', '""') + '"' if re.search(r'[",\n]', s) else s


def bondlist(S) -> str:
    """With one die, the columns are as they always were. With several, from and to name the die ("D2.7"), and two
    more columns say what the far end is and which die the coordinates are measured from: the first die's centre."""
    dies = M.placed_dies(S)
    many = len(dies) > 1
    cx, cy = M.die_to_board(dies[0].place, *M.die_centre(dies[0].die))
    out = ["seq,wire,net,from,to,x1_um,y1_um,z1_um,x2_um,y2_um,z2_um,type,length_um,peak_um" + (",to_kind,origin" if many else "")]

    def X(v): return to_fixed((v - cx) * 1000, 3)
    def Y(v): return to_fixed((cy - v) * 1000, 3)

    for i, w in enumerate(S.wires):
        e = M.wire_ends(S, w)
        if not e: continue
        p = M.wire_profile(S, w, e)
        first, second = (e.b, e.a) if p.reverse else (e.a, e.b)
        frm = _str(e.die.id) + "." + _str(e.pad.num) if many else "die." + _str(e.pad.num)
        to = e.land.id if e.land else _str(e.toDie.id) + "." + _str(e.toPad.num)
        far = e.land.net if e.land else e.toPad.net
        net = far if truthy(far) else e.pad.net if truthy(e.pad.net) else ""
        row = [i + 1, "W" + _pad2(i + 1), net, frm, to, X(first[0]), Y(first[1]), p.zEnd if p.reverse else p.zTop,
               X(second[0]), Y(second[1]), p.zTop if p.reverse else p.zEnd, p.type.name, to_fixed(p.span, 1),
               "" if p.choice else to_fixed(p.peak, 1)]
        if many: row += ["land" if e.land else "die", dies[0].id]
        out.append(",".join(_csv(v) for v in row))
    return "\r\n".join(out) + "\r\n"


# ---- wirebond.svg ----
# The drawing SPEC.md describes: one SVG unit is 1 um, y down, and every wb:kind element is drawn. The board is cropped
# to the bond area and shifted so it starts near 0. Each die group flips y, so its pads read as GDS numbers measured from
# the die's lower-left corner. Shapes with no wb:kind (artwork, balls, labels, the side view's loops) are decoration.
SVGNS, WBNS, INKNS = "http://www.w3.org/2000/svg", "urn:wbsvg:0.2", "http://www.inkscape.org/namespaces/inkscape"


def um(v) -> str:
    return n(js_round(v * 1000) / 1000)


def xe(s) -> str:
    return _str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def deep(hx) -> str:
    "Type colours are picked for the app's dark canvas, so the drawing darkens them to read on white."
    m = re.fullmatch(f"#({_DOT}{_DOT})({_DOT}{_DOT})({_DOT}{_DOT})", _str(hx))
    if not m: return "#8a6a1c"
    return "#" + "".join(format(int(js_round(parse_int(v, 16) * 0.72)), "02x") for v in m.groups())


CHOICE_INK = "#7d8a87"


def _brand_mark():
    "The wirebond.svg logo, for light backgrounds, ready to nest in a drawing: its view box, size and inner markup."
    src = BR.logoLight
    vb = [to_number(v) for v in re.split(r"\s+", re.search(r'viewBox="([^"]+)"', src)[1])]
    body = re.sub(r"\A[\s\S]*?<svg[^>]*>", "", src, count=1)
    body = re.sub(r"</svg>\s*\Z", "", body, count=1)
    body = re.sub(r"<title>[\s\S]*?</title>", "", body, count=1)
    body = re.sub(r"\s*\n\s*", "", body)
    return obj(viewBox=" ".join(num(v) for v in vb), w=vb[2], h=vb[3], body=body)


BRAND_MARK = _brand_mark()


def svg_metadata(design) -> str:
    "Dublin Core, as Inkscape writes it and shows under Document Properties, Metadata: what the file is and where it came from."
    return ('<metadata><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:dc="http://purl.org/dc/elements/1.1/"><rdf:Description rdf:about="">'
            f"<dc:title>{xe('Wire bond diagram: ' + _str(design))}</dc:title><dc:format>image/svg+xml</dc:format><dc:type>wire bond diagram, {xe(BR.name)} v0.2</dc:type>"
            f"<dc:description>{xe(BR.credit)}</dc:description><dc:source>{xe(BR.url)}</dc:source><dc:relation>{xe(BR.url + '/blob/main/SPEC.md')}</dc:relation>"
            f"<dc:contributor>{xe(BR.app)}</dc:contributor></rdf:Description></rdf:RDF></metadata>")


# ---- the board around the bond diagram ----
# A board substrate is written twice over. Its facts, the outline, fiducials and front-side parts, go in as data a
# reader can check against. Its front copper, silk and part outlines go in as a picture, which readers ignore. Both
# sit in the board view, in the same board coordinates as everything else. A lone footprint has no board.
def board_of(S):
    sub = S.substrate
    if not sub or sub.board.kind != "board" or not truthy(sub.bounds) or sub.board.props.wb_board == "none": return None
    x0, y0, x1, y1 = sub.bounds
    return obj(x0=x0, y0=y0, x1=x1, y1=y1, board=sub.board)


def pad_shape(p):
    "A footprint's pads as outlines in board mm: circles stay circles, anything else is its turned rectangle."
    if p.shape == "circle" or (p.shape == "oval" and abs(p.w - p.h) < 1e-9): return obj(circle=True, x=p.x, y=p.y, r=p.w / 2)
    hw, hh = p.w / 2, p.h / 2
    pts = []
    for a, b in ([-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]):
        x, y = kicad.rot(a, b, p.rot)
        pts += [p.x + x, p.y + y]
    return obj(pts=pts)


def box_of(pts):
    X, Y = pts[0::2], pts[1::2]
    return [_min(X), _min(Y), _max(X), _max(Y)]


_UNIQ_BAD = re.compile(r"[*?]|REF")


def board_facts(S, B):
    fids, parts, names = [], [], set()
    land_refs = {_str(l.ref) for l in S.lands}
    sub = S.substrate
    ring = B.board.fps[sub.selected] if isinstance(sub.selected, (int, float)) and sub.selected >= 0 else None

    def unique(want, fall):
        k = want if truthy(want) and not _UNIQ_BAD.search(_str(want)) and want not in names else None
        i = 1
        while not truthy(k):
            c = fall + str(i); i += 1
            if c not in names: k = c
        names.add(k)
        return k

    # A footprint whose marks the bond diagram already draws, as copper marks of the substrate, isn't drawn twice.
    marked = {id(m.fp) for m in (S.marks or [])}
    for m in S.marks or []: names.add(m.id)
    fid_fps = set()
    for f in kicad.fiducial_footprints(B.board, lambda fp: fp is ring or fp.layer != "F.Cu"):
        fid_fps.add(id(f.fp))
        if id(f.fp) not in marked: fids.append(obj(name=unique(f.fp.ref, "FID"), role=f.role, datum=f.datum, shape=pad_shape(f.pad)))
    for fp in B.board.fps:
        if fp.wbKind in ("die", "wire", "type_library") or fp is ring or fp.layer != "F.Cu" or id(fp) in fid_fps: continue
        if truthy(fp.wbKind) and fp.wbKind != "part": continue
        if _str(fp.ref) in land_refs and not ring: continue   # the whole board is the substrate, and this footprint is its lands
        crt = [v for g in fp.gfx if g.layer == "F.CrtYd" and g.pts and len(g.pts) >= 4 for v in g.pts]
        if crt: pts = crt
        else:
            pts = []
            for p in fp.pads:
                s = pad_shape(p)
                pts += [s.x - s.r, s.y - s.r, s.x + s.r, s.y + s.r] if s.circle else s.pts
        if not pts: continue
        h = to_number(fp.props.wb_height_um)
        parts.append(obj(name=unique(fp.ref, "P"), value=fp.value if truthy(fp.value) else fp.name, box=box_of(pts),
                         height=h if h > 0 else None, fromCourtyard=bool(crt)))
    return obj(fids=fids, parts=parts)


def board_picture(B, ox, oy, k):
    "The front of the board as SVG: one Inkscape layer per board layer, in board µm with the origin at (ox, oy)."
    def X(v): return num(js_round(v * 1000 - ox))
    def Y(v): return num(js_round(v * 1000 - oy))

    def path_of(pts, close):
        s = f"M{X(pts[0])} {Y(pts[1])}"
        for i in range(2, len(pts), 2): s += f"L{X(pts[i])} {Y(pts[i + 1])}"
        return s + "Z" if close else s

    L = {}

    def get(name):
        if name not in L: L[name] = obj(fill=[], strokes={}, circles=[], texts=[])
        return L[name]

    def add(name, g):
        if g.kind == "text":
            if not truthy(g.hide) and truthy(g.s): get(name).texts.append(g)
            return
        if not g.pts or len(g.pts) < 4: return
        T, closed = get(name), g.kind == "poly"
        if truthy(g.circle) and truthy(g.fill) and not truthy(g.w):
            T.circles.append(g.circle)
            return
        if closed and truthy(g.fill): T.fill.append(path_of(g.pts, True))
        if g.w is not None and g.w > 0 and not truthy(g.zone):
            w = js_round(g.w * 1000)
            T.strokes.setdefault(w, []).append(path_of(g.pts, closed))

    FRONT = ["F.Cu", "F.SilkS", "Edge.Cuts"]
    for g in B.board.gfx:
        if g.kind == "via": get("F.Cu").circles.append([g.x, g.y, g.d / 2])
        elif g.layer in FRONT: add(g.layer, g)
    pictured = B.board.props.wb_picture == "yes"   # opened from a .wb.svg: the picture already holds every pad
    for fp in B.board.fps:
        if fp.wbKind in ("die", "wire", "type_library"): continue
        front = fp.layer == "F.Cu"
        if pictured: continue
        for g in fp.gfx:
            if g.layer in FRONT and (front or g.layer == "Edge.Cuts"): add(g.layer, g)
        for p in fp.pads:
            if not any(l in ("F.Cu", "*.Cu", "F&B.Cu") for l in p.layers): continue
            s = pad_shape(p)
            if s.circle: get("F.Cu").circles.append([s.x, s.y, s.r])
            else: get("F.Cu").fill.append(path_of(s.pts, True))
    o = []
    for name in FRONT:
        T = L.get(name)
        if not T: continue
        cls = {"F.Cu": "bv-cu", "F.SilkS": "bv-silk", "Edge.Cuts": "bv-edge"}[name]
        o.append(f'<g inkscape:groupmode="layer" inkscape:label="{name}" class="{cls}">')
        if T.fill: o.append(f'<path d="{"".join(T.fill)}" class="f"/>')
        for w, ps in T.strokes.items(): o.append(f'<path d="{"".join(ps)}" class="s" stroke-width="{num(max(w, js_round(0.4 / k)))}"/>')
        for x, y, r in T.circles: o.append(f'<circle cx="{X(x)}" cy="{Y(y)}" r="{num(js_round(r * 1000))}" class="f"/>')
        for t in T.texts:
            size = js_round(t.size * 1000)
            turn = f' transform="rotate({n(-t.rot)} {X(t.x)} {Y(t.y)})"' if truthy(t.rot) else ""
            o.append(f'<text x="{X(t.x)}" y="{num(js_round(t.y * 1000 - oy + size * 0.35))}" font-size="{num(size)}" text-anchor="middle"{turn}>{xe(t.s)}</text>')
        o.append("</g>")
    return o


def wb_svg(S, opts=None) -> str:
    opts = opts or obj()
    rot = kicad.rot
    dies = M.stack_order(S)
    first = M.placed_dies(S)[0]
    ring = S.substrate.selectedRef if S.substrate and truthy(S.substrate.selectedRef) else "L"
    if truthy(opts.design): design = opts.design
    elif S.substrate:
        dz = S.substrate.board.props.wb_design
        design = dz if truthy(dz) else _EXT.sub("", S.substrate.fileName, count=1)
    else: design = first.die.name

    def land_name(l): return _str(l.id) if "." in _str(l.id) else f"{_str(l.ref if truthy(l.ref) else ring)}.{_str(l.id)}"

    wires = []
    for i, w in enumerate(S.wires):
        e = M.wire_ends(S, w)
        if e: wires.append(obj(w=w, e=e, prof=M.wire_profile(S, w, e), wn="W" + _pad2(i + 1), seq=i + 1))

    # The crop: every die, land, the paddle and both ends of every wire, with a margin.
    X, Y = [], []

    def box(x, y, w, h):
        r = hypot(w, h) / 2
        X.extend([x - r, x + r]); Y.extend([y - r, y + r])

    for d in dies:
        for x, y in M.die_corners(d): X.append(x); Y.append(y)
    for l in S.lands: box(l.x, l.y, l.w, l.h)
    if S.paddle: box(S.paddle.x, S.paddle.y, S.paddle.w, S.paddle.h)
    marks = S.marks or []
    fid_marks = [m for m in marks if m.role != "off"]
    tol_dies = [d for d in dies if truthy(M.tol_of(d))]
    letters = M.datum_letters(S)
    for m in marks: X.extend([m.box[0], m.box[2]]); Y.extend([m.box[1], m.box[3]])
    for r in wires: X.extend([r.e.a[0], r.e.b[0]]); Y.extend([r.e.a[1], r.e.b[1]])
    span0 = max(_max(X) - _min(X), _max(Y) - _min(Y), 0.5)
    mg = max(0.2, 0.06 * span0)
    # Every number in the file is measured from the board's top-left corner, so it's a position on the board. With no
    # board, from the crop's corner. The crop sits on a 0.1 mm grid from that origin, so a reopened file crops the same.
    B = board_of(S)
    gx = js_round(B.x0 * 1e6) / 1000 if B else 0
    gy = js_round(B.y0 * 1e6) / 1000 if B else 0
    cx0 = gx + math.floor(((_min(X) - mg) * 1000 - gx) / 100) * 100
    cy0 = gy + math.floor(((_min(Y) - mg) * 1000 - gy) / 100) * 100
    PW = gx + math.ceil(((_max(X) + mg) * 1000 - gx) / 100) * 100 - cx0
    PH = gy + math.ceil(((_max(Y) + mg) * 1000 - gy) / 100) * 100 - cy0
    ox, oy = (gx, gy) if B else (cx0, cy0)
    KX, KY = cx0 - ox, cy0 - oy   # the crop's corner in the file

    def px(v): return um(v * 1000 - ox)
    def py(v): return um(v * 1000 - oy)

    U = max(PW, PH) / 100   # one text unit, so the lettering scales with the drawing
    fs = {"h": 2.6 * U, "t": 1.8 * U, "s": 1.4 * U}

    o = []

    def layer(label, attrs=None): return f'<g inkscape:groupmode="layer" inkscape:label="{xe(label)}"{" " + attrs if attrs else ""}>'

    right = KX + PW   # the widest any text reaches, from an average glyph width, so the view box holds it

    def text(x, y, cls, s, extra=None):
        nonlocal right
        if cls in fs: right = max(right, x + _len(s) * fs[cls] * 0.56)
        return f'<text x="{um(x)}" y="{um(y)}" class="{cls}"{" " + extra if extra else ""}>{xe(s)}</text>'

    def title(s): return f"<title>{xe(s)}</title>"

    o.append(text(KX, KY - 1.4 * U, "h", f"{_str(design)}: top view (1 unit = 1 µm, true scale)"))
    o.append(f'<rect x="{um(KX)}" y="{um(KY)}" width="{um(PW)}" height="{um(PH)}" class="sub"/>')

    # substrate: lands and the paddle
    o.append(layer("substrate"))
    if S.paddle:
        p = S.paddle
        turn = f' transform="rotate({n(-p.rot)} {px(p.x)} {py(p.y)})"' if truthy(p.rot) else ""
        o.append(f'<rect x="{px(p.x - p.w / 2)}" y="{py(p.y - p.h / 2)}" width="{um(p.w * 1000)}" height="{um(p.h * 1000)}"{turn} class="cu paddle">'
                 f"{title('Die paddle ' + (_str(p.ref) if truthy(p.ref) else '') + ' ' + (_str(p.num) if truthy(p.num) else ''))}</rect>")
    for l0 in S.lands:
        # A land turned a quarter turn is still an upright rectangle, so it's written as one, with its sides swapped: a
        # reader takes a land's x, y, width and height as its extent. Only other angles need a transform.
        qt = _fmod(_fmod(js_round(l0.rot if truthy(l0.rot) else 0), 180) + 180, 180)
        l = obj(l0, w=l0.h, h=l0.w, rot=0) if qt == 90 else obj(l0, rot=0) if qt == 0 else l0
        rx = (min(l.w, l.h) / 2 if l.shape in ("circle", "oval")
              else min(l.w, l.h) * (l.rr if truthy(l.rr) else 0.25) if l.shape == "roundrect" else 0)
        rxs = f' rx="{um(rx * 1000)}"' if truthy(rx) else ""
        turn = f' transform="rotate({n(-l.rot)} {px(l.x)} {py(l.y)})"' if truthy(l.rot) else ""
        nets = f' wb:net="{xe(l.net)}"' if truthy(l.net) else ""
        o.append(f'<rect x="{px(l.x - l.w / 2)}" y="{py(l.y - l.h / 2)}" width="{um(l.w * 1000)}" height="{um(l.h * 1000)}"{rxs}{turn} class="cu" wb:kind="land" wb:name="{xe(land_name(l))}"{nets}>'
                 f"{title(land_name(l) + (' net ' + _str(l.net) if truthy(l.net) else ', no net'))}</rect>")
    # The substrate's copper marks. One picked as a fiducial is data: a board fiducial drawn as the copper it is, so the
    # bonder finds the board by the layer its lands are on. The rest are copper with no wb:kind, so the drawing is the board's.
    for m in marks:
        use = m.role != "off"
        shape = "a plus" if m.shape == "cross" else "a dot" if m.shape == "dot" else "a rectangle" if m.shape == "square" else "a shape"
        what = (f"{shape} on front copper, {n(float(to_fixed(m.w * 1000, 1)))} × {n(float(to_fixed(m.h * 1000, 1)))} µm, "
                f"{'drawn in' if m['from'] == 'copper' else 'a pad of'} {_str(m.ref)}")
        words = (f"{_str(m.id)} fiducial, {'align: a machine may fit to it' if m.role == 'align' else 'orient: a mark for people'}; {what}"
                 if use else f"{_str(m.id)}: copper mark, not a fiducial; {what}")
        dm = m.datum if use and tol_dies and truthy(m.datum) else None
        at = (f'class="cu fid" wb:kind="fiducial" wb:name="{xe(m.id)}" wb:role="{_str(m.role)}"{f" wb:datum={chr(34)}{_str(dm)}{chr(34)}" if dm else ""}'
              if use else 'class="cu mark"')
        if dm: words += f"; datum {_str(dm)}"
        if truthy(m.circle):
            o.append(f'<circle cx="{px(m.circle[0])}" cy="{py(m.circle[1])}" r="{um(m.circle[2] * 1000)}" {at}>{title(words)}</circle>')
        else:
            pts = [px(v) + "," + py(m.pts[i + 1]) for i, v in enumerate(m.pts) if i % 2 == 0]
            o.append(f'<path d="M{" L".join(pts)} Z" {at}>{title(words)}</path>')
    o.append("</g>")

    # dies, lowest first, each with its artwork under it
    art_px = opts.artPx if truthy(opts.artPx) else 1024
    for d in dies:
        die, P = d.die, d.place
        Wd, Hd = (die.x1 - die.x0) * 1000, (die.y1 - die.y0) * 1000
        turn = f" rotate({n(-P.rot)})" if truthy(_fmod(P.rot, 360)) else ""
        if die.artCanvas and opts.art is not False:
            art = art_for_kicad(die.artCanvas, art_px)
            href = "".join(s[1:-1] for s in art.lines)
            o.append(f'<g transform="translate({px(P.x)} {py(P.y)}){turn}">{title(_str(die.name) + " artwork")}<image x="{um(die.x0 * 1000)}" y="{um(die.y0 * 1000)}" width="{um(Wd)}" height="{um(Hd)}" preserveAspectRatio="none" href="data:image/png;base64,{href}"/></g>')
        tx, ty = rot(die.x0, die.y1, P.rot)
        info = die.info or obj()
        sup = M.die_support(S, d)
        cell = f' wb:gds-cell="{xe(info.cell)}"' if truthy(info.cell) else ""
        pl = f' wb:pad-layer="{xe(info.padLayer)}"' if truthy(info.padLayer) else ""
        o.append(layer("die " + _str(d.id), f'transform="translate({px(P.x + tx)} {py(P.y + ty)}){turn} scale(1 -1)" wb:kind="die" wb:name="{xe(d.id)}"{cell}{pl}'))
        arts = " art" if die.artCanvas and opts.art is not False else ""
        o.append(f'<rect x="0" y="0" width="{um(Wd)}" height="{um(Hd)}" class="die{arts}" wb:kind="outline">'
                 f"{title(f'{_str(d.id)}: {_str(die.name)}, {n(Wd / 1000)} × {n(Hd / 1000)} mm' + (', on ' + _str(sup.id) if sup else ''))}</rect>")
        for p in die.pads:
            nets = f' wb:net="{xe(p.net)}"' if truthy(p.net) else ""
            o.append(f'<rect x="{um((p.x - p.w / 2 - die.x0) * 1000)}" y="{um((die.y1 - p.y - p.h / 2) * 1000)}" width="{um(p.w * 1000)}" height="{um(p.h * 1000)}" class="pad" wb:kind="pad" wb:name="{xe(p.num)}"{nets}>'
                     f"{title(f'{_str(d.id)} pad {_str(p.num)}' + (' net ' + _str(p.net) if truthy(p.net) else ''))}</rect>")
        o.append("</g>")

    # wires, then the balls and land labels drawn from them
    def ink(T): return CHOICE_INK if M.is_bonder_choice(T) else deep(T.colour)
    def width_of(r): return M.CHOICE_TUBE_UM if r.prof.choice else r.prof.type.d
    dash = f' stroke-dasharray="{um(3 * M.CHOICE_TUBE_UM)} {um(2 * M.CHOICE_TUBE_UM)}"'
    o.append(layer("wires"))
    for r in wires:
        e, prof = r.e, r.prof
        T = prof.type
        far = e.land.net if e.land else e.toPad.net
        net = far if truthy(far) else e.pad.net if truthy(e.pad.net) else ""
        to = land_name(e.land) if e.land else _str(e.toDie.id) + "." + _str(e.toPad.num)
        what = M.type_label(T.name) if prof.choice else f"{_str(T.material)} {_str(T.d)} µm {_str(T.style)}, {_str(T.name)}"
        nets = f' wb:net="{xe(net)}"' if truthy(net) else ""
        o.append(f'<line x1="{px(e.a[0])}" y1="{py(e.a[1])}" x2="{px(e.b[0])}" y2="{py(e.b[1])}" stroke-width="{um(width_of(r))}" stroke="{ink(T)}"{dash if prof.dashed else ""} class="w" wb:kind="wire" wb:name="{r.wn}" wb:from="{xe(_str(e.die.id) + "." + _str(e.pad.num))}" wb:to="{xe(to)}"{"" if e.land else " wb:to-kind=" + chr(34) + "die" + chr(34)} wb:profile="{xe(T.name)}" wb:seq="{r.seq}"{nets}>'
                 f"{title(f'{r.wn}' + (' ' + _str(net) if truthy(net) else '') + f': {_str(e.die.id)}.{_str(e.pad.num)} to {to}, {what}, {n(e.len)} mm, seq {r.seq}')}</line>")
    o += ["</g>", layer("bonds (derived)")]
    for r in wires:
        if r.prof.choice: continue
        at = r.e.b if r.prof.reverse else r.e.a
        o.append(f'<circle cx="{px(at[0])}" cy="{py(at[1])}" r="{um(1.3 * r.prof.type.d)}" fill="{ink(r.prof.type)}"/>')
    o += ["</g>", layer("labels (derived)")]
    for l in S.lands:
        if not truthy(l.net): continue
        size = min(1.2 * U, min(l.w, l.h) * 1000 * 0.45)
        o.append(f'<text x="{px(l.x)}" y="{um(l.y * 1000 - oy + size * 0.35)}" class="lab" font-size="{um(size)}" text-anchor="middle">{xe(l.net)}</text>')
    # A ring round each fiducial and its name, so the eye finds them as the camera does. The name goes on the side away from the lands.
    mid_x = sum(l.x for l in S.lands) / len(S.lands) if S.lands else 0
    for m in fid_marks:
        r = max(m.w, m.h) * 1000 * 0.8
        size = min(1.2 * U, max(r, 0.6 * U))
        out = 1 if m.cx >= mid_x else -1
        o.append(f'<circle cx="{px(m.cx)}" cy="{py(m.cy)}" r="{um(r)}" class="fidring" stroke-width="{um(0.12 * U)}"/>')
        o.append(f'<text x="{um(m.cx * 1000 - ox + out * (r + 0.3 * U))}" y="{um(m.cy * 1000 - oy + size * 0.35)}" class="fidlab" font-size="{um(size)}"{" text-anchor=" + chr(34) + "end" + chr(34) if out < 0 else ""}>'
                 f"{xe(_str(m.id)[_len(m.ref) + 1:])} {_str(m.role)}</text>")
    o.append("</g>")

    # Placement tolerance (draft). For each die that has one, one group holds it: its wb: attributes are the data, and
    # the tolerance indicator drawn inside it is the same rule for people, both written from the same numbers here. The
    # zone circles and the datum flags are drawn from it too, as decoration with no wb:kind. See SPEC.md.
    def gsw(g): return f'stroke-width="{um(0.08 * g)}"'

    def datum_flag(k, x, y, ux, uy, g):
        "A datum flag: a filled triangle on the feature at x, y, then a boxed letter along ux, uy. g sets its size."
        qx, qy = -uy, ux
        bx, by = x + ux * 2.4 * g, y + uy * 2.4 * g
        return (f'<path d="M{um(x + 0.6 * g * qx)} {um(y + 0.6 * g * qy)} L{um(x - 0.6 * g * qx)} {um(y - 0.6 * g * qy)} L{um(x + 0.8 * g * ux)} {um(y + 0.8 * g * uy)} Z" class="gdf"/>'
                f'<line x1="{um(x + 0.8 * g * ux)}" y1="{um(y + 0.8 * g * uy)}" x2="{um(x + 1.6 * g * ux)}" y2="{um(y + 1.6 * g * uy)}" class="gd" {gsw(g)}/>'
                f'<rect x="{um(bx - 0.8 * g)}" y="{um(by - 0.8 * g)}" width="{um(1.6 * g)}" height="{um(1.6 * g)}" class="gdb" {gsw(g)}/>'
                f'<text x="{um(bx)}" y="{um(by + 0.37 * g)}" font-size="{um(1.05 * g)}" text-anchor="middle" class="gdt">{k}</text>')

    if tol_dies:
        o.append(layer("placement tolerance"))
        ks = letters.split(" ")
        for d in tol_dies:
            t, P, die = M.tol_of(d), M.tol_pads(S, d), d.die

            def at(x, y, d=d):
                a, b = M.die_to_board(d.place, x, y)
                return [a * 1000 - ox, b * 1000 - oy]

            for p in P:
                x, y = at(p.x, p.y)
                o.append(f'<circle cx="{um(x)}" cy="{um(y)}" r="{um(t / 2)}" class="zone" stroke-width="{um(max(1, t / 25))}"/>')
            # The indicator, sized to the die: the symbol, the diameter and CZ, then a box per datum. It sits clear of the
            # die and its wires, off their top-left corner, as a drawing places one, and inside the crop.
            g = min(U, min(die.x1 - die.x0, die.y1 - die.y0) * 1000 / 18)
            G, clr = 1.2 * g, M.tol_clear(S, d)
            label, H = f"⌀{n(t)} CZ", 1.8 * g
            xs = [0, 2.2 * g, 3 * g + 0.62 * g * _len(label)]
            for _ in ks: xs.append(xs[-1] + 1.6 * g)
            fw = xs[-1]
            fx = max(clr[0] * 1000 - ox - G - fw, KX + 0.5 * g)
            fy = max(clr[1] * 1000 - oy - G - H, KY + 1.6 * g)
            XS = [fx + v for v in xs]
            cy = fy + H / 2
            sx, sx0 = (XS[0] + XS[1]) / 2, XS[-1]
            sx1 = sx0 + G
            words = (f"Position, diameter {n(t)} µm, combined zone (CZ), datums {' | '.join(ks)}: the centre of each of the {len(P)} "
                     f"bonded pads of {_str(d.id)} lies in a {n(t)} µm circle around its nominal place, and the circles move together")
            o.append(f'<g wb:kind="tolerance" wb:applies-to="{xe(d.id)}" wb:char="position" wb:tol="{n(t)}" wb:modifier="CZ" wb:datums="{letters}">{title(words)}')
            o.append(f'<rect x="{um(fx)}" y="{um(fy)}" width="{um(XS[-1] - fx)}" height="{um(H)}" class="gdb" {gsw(g)}/>')
            for x in XS[1:-1]: o.append(f'<line x1="{um(x)}" y1="{um(fy)}" x2="{um(x)}" y2="{um(fy + H)}" class="gd" {gsw(g)}/>')
            o.append(f'<circle cx="{um(sx)}" cy="{um(cy)}" r="{um(0.5 * g)}" class="gd" {gsw(g)}/><path d="M{um(sx - 0.8 * g)} {um(cy)} H{um(sx + 0.8 * g)} M{um(sx)} {um(cy - 0.8 * g)} V{um(cy + 0.8 * g)}" class="gd" {gsw(g)}/>')
            for i, s in enumerate([label, *ks]):
                o.append(f'<text x="{um((XS[i + 1] + XS[i + 2]) / 2)}" y="{um(cy + 0.37 * g)}" font-size="{um(1.05 * g)}" text-anchor="middle" class="gdt">{xe(s)}</text>')
            o.append(f'<text x="{um(fx)}" y="{um(fy - 0.4 * g)}" font-size="{um(1.05 * g)}" class="gdt">{len(P)}×</text>')
            # The leader: a short shoulder from the indicator's right end, then straight to the edge of the bonded pad
            # nearest it, with its arrow on the pad.
            cands = [obj(p=p, c=at(p.x, p.y)) for p in P]
            near = sorted(cands, key=lambda a: hypot(a.c[0] - sx1, a.c[1] - cy))[0]
            px_, py_ = near.c
            Ld = hypot(px_ - sx1, py_ - cy) or 1
            ux, uy = (px_ - sx1) / Ld, (py_ - cy) / Ld
            quarter = js_round(_fmod(_fmod(d.place.rot, 180) + 180, 180)) == 90
            hw = (near.p.h if quarter else near.p.w) * 500
            hh = (near.p.w if quarter else near.p.h) * 500
            e = min(hw / abs(ux) if truthy(ux) else 1e9, hh / abs(uy) if truthy(uy) else 1e9)
            ex, ey, a, w = px_ - ux * e, py_ - uy * e, 0.8 * g, 0.28 * g
            o.append(f'<polyline points="{um(sx0)},{um(cy)} {um(sx1)},{um(cy)} {um(ex - ux * a * 0.9)},{um(ey - uy * a * 0.9)}" class="gd" {gsw(g)}/>')
            o.append(f'<path d="M{um(ex)} {um(ey)} L{um(ex - ux * a - uy * w)} {um(ey - uy * a + ux * w)} L{um(ex - ux * a + uy * w)} {um(ey - uy * a - ux * w)} Z" class="gdf"/>')
            o.append("</g>")
        # B and C, on their fiducials, above each one.
        for m in M.datum_marks(S): o.append(datum_flag(m.datum, m.cx * 1000 - ox, m.box[1] * 1000 - oy, 0, -1, U))
        o.append("</g>")

    # Side view: z up is -y. Layers are true thickness; the loops are each wire seen from the front, as decoration.
    sub = re.search(r"\(general" + _S + r"*\(thickness" + _S + r"+([0-9.]+)\)", S.substrate.text) if S.substrate and truthy(S.substrate.text) else None
    subT = to_number(sub[1]) * 1000 if sub else 800   # what board_from_footprint gives a footprint substrate
    glob = to_number(R.value(S, "globTop")) if truthy(R.on(S, "globTop")) else 0
    peak = max([0] + [M.die_top(S, d) for d in dies] + [r.prof.peak for r in wires] + [glob])
    Y0 = KY + PH + 6 * U + peak
    o.append(text(KX, KY + PH + 4 * U, "h", "Side view, looking along +y (true scale, z up)"))
    o.append(layer("stack", f'transform="translate(0 {um(Y0)})" wb:kind="stack"'))

    def lay(name, role, x0, x1, z, t, extra, words):
        return f'<rect x="{um(x0)}" y="{um(-(z + t))}" width="{um(x1 - x0)}" height="{um(t)}" class="L-{role}" wb:kind="layer" wb:name="{xe(name)}" wb:role="{role}"{extra or ""}>{title(words)}</rect>'

    layers = [obj(name="SUB", role="substrate", z=-subT, t=subT, words=f"Substrate, {n(subT)} µm{'' if sub else ' assumed'}")]
    # With a placement tolerance, the substrate's top face is datum A, flagged near its left end.
    o.append(lay("SUB", "substrate", KX, KX + PW, -subT, subT, ' wb:datum="A"' if tol_dies else "", layers[0].words + ("; its top face is datum A" if tol_dies else "")))
    if tol_dies: o.append(datum_flag("A", KX + 3 * U, 0, 0, -1, U))
    for d in dies:
        xs = [c[0] * 1000 - ox for c in M.die_corners(d)]
        x0, x1 = _min(xs), _max(xs)
        top, bot, base = M.die_top(S, d), M.die_bottom(S, d), M.die_base(S, d)
        if bot - base > 0:
            words = f"{_str(d.id)} attach, {n(bot - base)} µm assumed"
            o.append(lay(_str(d.id) + " attach", "attach", x0 - 10, x1 + 10, base, bot - base, "", words))
            layers.append(obj(name=_str(d.id) + " attach", z=base, t=bot - base, words=words))
        words = f"{_str(d.id)} die, {n(top - bot)} µm assumed"
        o.append(lay(d.id, "die", x0, x1, bot, top - bot, "", words))
        layers.append(obj(name=d.id, z=bot, t=top - bot, words=words))
    if truthy(glob):
        xs = [x * 1000 - ox for x in [v for r in wires for v in (r.e.a[0], r.e.b[0])] + [c[0] for d in dies for c in M.die_corners(d)]]
        x0, x1 = max(KX, _min(xs) - 200), min(KX + PW, _max(xs) + 200)
        words = f"Glob top, {n(glob)} µm from the DRC rules"
        o.append(lay("glob top", "mold", x0, x1, 0, glob, "", words))
        layers.append(obj(name="glob top", z=0, t=glob, words=words))
    for r in wires:
        e, prof = r.e, r.prof
        ux = (e.b[0] - e.a[0]) / (e.len if truthy(e.len) else 1)
        pts = []
        for p in prof.curve:
            s = prof.span - p[0] if prof.reverse else p[0]
            pts.append(f"{um(e.a[0] * 1000 - ox + ux * s)},{um(-p[1])}")
        o.append(f'<polyline points="{" ".join(pts)}" class="w" stroke="{ink(prof.type)}" stroke-width="{um(width_of(r))}"{dash if prof.dashed else ""}/>')
    o.append("</g>")
    bottom0 = Y0 + subT

    # The right-hand column: loop profiles, stack, key.
    used = [t for t in S.types if any(r.prof.type is t for r in wires)]

    def spans(t): return sorted(r.prof.span for r in wires if r.prof.type is t)

    def ref_span(t):
        s = spans(t)
        return js_round(s[len(s) >> 1] / 10) * 10 if s else 1000

    refs = [ref_span(t) for t in used]
    max_ref = max([1000] + refs)
    CX = KX + PW + 8 * U
    TX = CX + max_ref + 3 * U
    yy = KY
    o.append(text(CX, KY - 1.4 * U, "h", "Loop profiles (drawn at reference span)"))
    for i, t in enumerate(used):
        ref = refs[i]
        if M.is_bonder_choice(t):
            h = 2 * U
            o.append(layer("profile " + _str(t.name), f'transform="translate({um(CX)} {um(yy + h)})" wb:kind="profile" wb:name="{xe(t.name)}" wb:choice="{"generic" if truthy(t.generic) else "undefined"}"'))
            o.append(f'<line x1="0" y1="0" x2="{um(ref)}" y2="0" class="w" stroke="{CHOICE_INK}" stroke-width="{num(M.CHOICE_TUBE_UM)}"{"" if truthy(t.generic) else dash}>{title(M.type_label(t.name))}</line></g>')
            o.append(text(TX, yy + U, "t", M.type_label(t.name)))
            o.append(text(TX, yy + 3 * U, "s", "Chosen on purpose: wire and loop are picked at the bonder." if truthy(t.generic) else "Nobody has said: no wire or loop given."))
            o.append(text(TX, yy + 4.8 * U, "s", f"No size or loop: drawn {num(M.CHOICE_TUBE_UM)} µm wide, and loop checks skip it."))
            yy += 8 * U
            continue
        ctrl, curve = M.loop_pts(t.moves, ref, 0), M.loop_curve(t, ref, 0)
        top = max([0] + [p[1] for p in curve])
        h = max(top, 2 * U)
        o.append(layer("profile " + _str(t.name), f'transform="translate({um(CX)} {um(yy + h)})" wb:kind="profile" wb:name="{xe(t.name)}" wb:material="{xe(t.material)}" wb:style="{xe(t.style)}" wb:dir="{xe(t.dir)}" wb:moves="{xe(t.moves)}" wb:interp="{xe(t.interp)}" wb:ref-span="{um(ref)}"'))
        o.append(f'<polyline points="{" ".join(um(p[0]) + "," + um(-p[1]) for p in ctrl)}" class="w ctrl" stroke="{ink(t)}" stroke-width="{um(t.d)}">{title(f"{_str(t.name)} moves {_str(t.moves)}")}</polyline>')
        o.append(f'<line x1="0" y1="0" x2="{um(ref)}" y2="0" class="base"/>')
        if t.interp != "polyline": o.append(f'<polyline points="{" ".join(um(p[0]) + "," + um(-p[1]) for p in curve)}" class="w" stroke="{ink(t)}" stroke-width="{um(t.d)}"/>')
        o.append("</g>")
        o.append(text(TX, yy + U, "t", f"{_str(t.name)}: {_str(t.material)} {_str(t.d)} µm, {_str(t.style)}"))
        o.append(text(TX, yy + 3 * U, "s", f"{'reverse, first bond on the land' if t.dir == 'reverse' else 'forward, first bond on the die'}; moves {_str(t.moves)}"))
        o.append(text(TX, yy + 4.8 * U, "s", f"control points at {n(ref)} µm span, {_str(t.interp)} between them"))
        yy += max(h, 5 * U) + 3 * U
    yy += 3 * U
    o.append(text(CX, yy, "h", "Stack")); yy += 3 * U
    for L in layers[::-1]:
        o.append(text(CX, yy, "t", f"{L.words}, z {n(L.z)} to {n(L.z + L.t)}")); yy += 2.4 * U
    yy += 3 * U
    o.append(text(CX, yy, "h", "Key")); yy += 3 * U
    for t in used:
        n_ = sum(1 for r in wires if r.prof.type is t)
        o.append(f'<line x1="{um(CX)}" y1="{um(yy - 0.5 * U)}" x2="{um(CX + 4 * U)}" y2="{um(yy - 0.5 * U)}" class="w" stroke="{ink(t)}" stroke-width="{um(0.6 * U)}"{f" stroke-dasharray={chr(34)}{um(U)} {um(0.6 * U)}{chr(34)}" if M.is_undefined_type(t) else ""}/>')
        o.append(text(CX + 5.5 * U, yy, "t", f"{M.type_label(t.name)}: {n_} wire{'' if n_ == 1 else 's'}")); yy += 2.4 * U
    yy += 2 * U
    gap = R.value(S, "wireGap") if truthy(R.on(S, "wireGap")) else None
    edge = R.value(S, "edgeClear") if truthy(R.on(S, "edgeClear")) else None
    lines = [f"{len(wires)} wires on {len(dies)} die. Hover any wire, pad, land or layer for details."]
    if marks:
        lines.append(f"Board fiducials on the substrate copper: {', '.join(_str(m.id) + ' ' + _str(m.role) for m in fid_marks)}." if fid_marks
                     else f"{len(marks)} copper mark{'' if len(marks) == 1 else 's'} on the substrate, none used as a fiducial.")
    lines += [f"Placement tolerance, draft: {_str(d.id)} position ⌀{n(M.tol_of(d))} CZ | {' | '.join(letters.split(' '))} on its {len(M.tol_pads(S, d))} bonded pads." for d in tol_dies]
    if gap is not None or edge is not None:
        bits = ([f"wire gap {n(gap)} µm"] if gap is not None else []) + ([f"die edge clearance {n(edge)} µm"] if edge is not None else [])
        lines.append(f"Rules: {', '.join(bits)}.")
    else: lines.append("No wire gap or edge clearance rule set.")
    lines.append("Die thickness and attach are assumed. Written by Wire Bond Bench.")
    for s in lines:
        o.append(text(CX, yy, "s", s)); yy += 2.2 * U

    # The board view: the whole board under the key, at a round scale. Inside it, coordinates are the same board
    # coordinates as the rest of the file; its transform only places the drawing on the sheet.
    if B:
        F = board_facts(S, B)
        BW, BH = (B.x1 - B.x0) * 1000, (B.y1 - B.y0) * 1000
        want = min(1, 0.55 * PW / BW, 0.75 * PH / BH)
        k = next((v for v in [1, 0.5, 0.4, 0.25, 0.2, 0.1, 0.05, 0.04, 0.025, 0.02, 0.01, 0.005, 0.0025, 0.002, 0.001] if v <= want), None) or want

        def line(w): return n(float(to_fixed(w / k, 1)))   # a stroke that keeps its width on the sheet

        yy += 3 * U
        o.append(text(CX, yy, "h", f"Board, top view (1 : {n(1 / k)})")); yy += 1.6 * U
        o.append(f'<g transform="translate({um(CX)} {um(yy)}) scale({n(k)})" wb:kind="board" inkscape:groupmode="layer" inkscape:label="board view">')
        o.append(f'<rect x="0" y="0" width="{um(BW)}" height="{um(BH)}" class="bv-board"/>')
        o += board_picture(B, ox, oy, k)
        o.append(layer("parts"))
        for p in F.parts:
            a, b, c, d_ = p.box
            w, h = (c - a) * 1000, (d_ - b) * 1000
            size = min(fs["s"] / k * 0.7, max(w, h) * 0.45)
            hgt = f' wb:height="{n(p.height)}"' if truthy(p.height) else ""
            words = f"{_str(p.name)}: {_str(p.value)}, {'its courtyard' if p.fromCourtyard else 'its pads, as it has no courtyard'}, {n(p.height) + ' µm tall' if truthy(p.height) else 'height not given'}"
            o.append(f'<rect x="{px(a)}" y="{py(b)}" width="{um(w)}" height="{um(h)}" class="bv-part" stroke-width="{line(0.15 * U)}" wb:kind="part" wb:name="{xe(p.name)}"{hgt}>{title(words)}</rect>')
            o.append(f'<text x="{um((a + c) / 2 * 1000 - ox)}" y="{um((b + d_) / 2 * 1000 - oy + size * 0.35)}" font-size="{um(size)}" text-anchor="middle" class="bv-ref">{xe(p.name)}</text>')
        o.append("</g>")
        # Each die with its artwork, placed and turned as in the bond diagram, so the board view shows which way round it
        # goes. A smaller copy, as the board view is drawn small, made from the image the diagram holds, so a reopened file
        # writes it the same. Its title isn't "<name> artwork", so a reader doesn't take it for the die's.
        for d in dies:
            die, P = d.die, d.place
            has_art = bool(die.artCanvas) and opts.art is not False
            if has_art:
                art = art_for_kicad(shrink(die.artCanvas, art_px), 384)
                turn = f" rotate({n(-P.rot)})" if truthy(_fmod(P.rot, 360)) else ""
                href = "".join(s[1:-1] for s in art.lines)
                o.append(f'<g transform="translate({px(P.x)} {py(P.y)}){turn}">{title(_str(die.name) + ", on the board")}<image x="{um(die.x0 * 1000)}" y="{um(die.y0 * 1000)}" width="{um((die.x1 - die.x0) * 1000)}" height="{um((die.y1 - die.y0) * 1000)}" preserveAspectRatio="none" href="data:image/png;base64,{href}"/></g>')
            o.append(f'<path d="M{" L".join(px(x) + " " + py(y) for x, y in M.die_corners(d))} Z" class="bv-die{" art" if has_art else ""}" stroke-width="{line(0.1 * U)}"/>')
        o.append(f'<rect x="{um(KX)}" y="{um(KY)}" width="{um(PW)}" height="{um(PH)}" class="bv-crop" stroke-width="{line(0.25 * U)}" stroke-dasharray="{line(1.2 * U)} {line(0.7 * U)}">{title("The area the bond diagram above shows")}</rect>')
        o.append(f'<rect x="0" y="0" width="{um(BW)}" height="{um(BH)}" class="bv-outline" stroke-width="{line(0.2 * U)}" wb:kind="outline" wb:name="board">{title(f"Board outline, {n(BW / 1000)} × {n(BH / 1000)} mm, the extent of its Edge.Cuts")}</rect>')
        for f in F.fids:
            s = f.shape
            dat = f' wb:datum="{xe(f.datum)}"' if truthy(f.datum) else ""
            at = f'class="bv-fid" wb:kind="fiducial" wb:name="{xe(f.name)}" wb:role="{_str(f.role)}"{dat}'
            words = title(f"{_str(f.name)} fiducial, {'align: a machine may fit to it' if f.role == 'align' else 'orient: a mark for people'}{', datum ' + _str(f.datum) if truthy(f.datum) else ''}")
            if s.circle: o.append(f'<circle cx="{px(s.x)}" cy="{py(s.y)}" r="{um(s.r * 1000)}" {at}>{words}</circle>')
            else: o.append(f'<path d="M{" L".join(px(s.pts[i]) + "," + py(s.pts[i + 1]) for i in (0, 2, 4, 6))} Z" {at}>{words}</path>')
        o.append("</g>")
        right = max(right, CX + BW * k)
        yy += BH * k + 2 * U
        nf, np_ = len(F.fids), len(F.parts)
        o.append(text(CX, yy, "s", f"{nf} fiducial{'' if nf == 1 else 's'} and {np_} front-side part{'' if np_ == 1 else 's'} on the board. Dashed: the diagram's area.")); yy += 2.2 * U

    # Where the file came from, last in the right-hand column: the wirebond.svg logo, linked to the project, and one line
    # under it. Decoration, with no wb:kind, so readers pass over it.
    yy += 2 * U
    LH = 5 * U
    LW = LH * BRAND_MARK.w / BRAND_MARK.h
    o.append(f'<a href="{xe(BR.url)}" target="_blank" class="madewith">{title(BR.credit)}<svg x="{um(CX)}" y="{um(yy)}" width="{um(LW)}" height="{um(LH)}" viewBox="{BRAND_MARK.viewBox}">{BRAND_MARK.body}</svg></a>')
    right = max(right, CX + LW)
    yy += LH + 1.8 * U
    o.append(text(CX, yy, "s", f"Made with {BR.name}: {re.sub(r'^https://', '', BR.url)}")); yy += 2.2 * U

    VX, VY = KX - 2 * U, KY - 5 * U
    VW, VH = right + 2 * U - VX, max(bottom0, yy) + 3 * U - VY
    style = (f"text{{font-family:Helvetica,Arial,sans-serif;fill:#222}}.h{{font-size:{um(fs['h'])}px;font-weight:bold}}.t{{font-size:{um(fs['t'])}px}}.s{{font-size:{um(fs['s'])}px;fill:#555}}"
             ".sub{fill:#eef3ea;stroke:#9aa;stroke-width:4}.cu{fill:#d9a441}.paddle{fill-opacity:.5}.die{fill:#c9ccd6;stroke:#667;stroke-width:4}.die.art{fill:none}.pad{fill:#f7f7fa;fill-opacity:.85;stroke:#445;stroke-width:2}"
             ".w{fill:none;stroke-linecap:round;stroke-linejoin:round}.ctrl{stroke-opacity:.35}.base{stroke:#bbb;stroke-width:4}.lab{fill:#333}"
             + (".mark{fill-opacity:.55}.fid{stroke:#0b7a66;stroke-width:4}.fidring{fill:none;stroke:#0b7a66}.fidlab{fill:#0b7a66;font-weight:bold}" if marks else "")
             + (".zone{fill:#e67e22;fill-opacity:.35;stroke:#e67e22}.gd{fill:none;stroke:#222}.gdb{fill:#fff;stroke:#222}.gdf,.gdt{fill:#222}" if tol_dies else "")
             + ".L-substrate{fill:#eef3ea;stroke:#9aa;stroke-width:4}.L-attach{fill:#888}.L-die{fill:#c9ccd6;stroke:#667;stroke-width:4}.L-mold{fill:#7aa7c7;fill-opacity:.18;stroke:#7aa7c7;stroke-width:4;stroke-dasharray:30 20}"
             + (".bv-board{fill:#e4ede5}.bv-cu .f{fill:#c99a3d;fill-opacity:.55}.bv-cu .s{fill:none;stroke:#c99a3d;stroke-opacity:.55;stroke-linecap:round;stroke-linejoin:round}"
                ".bv-silk .f{fill:#3a4442}.bv-silk .s{fill:none;stroke:#3a4442;stroke-linecap:round;stroke-linejoin:round}.bv-silk text{fill:#3a4442}.bv-edge .s{fill:none;stroke:#2b3532}"
                ".bv-part{fill:#7b5cb8;fill-opacity:.08;stroke:#7b5cb8}.bv-ref{fill:#5b3f96}.bv-die{fill:#c9ccd6;stroke:#667}.bv-die.art{fill:none}.bv-crop{fill:none;stroke:#b03a8c}.bv-outline{fill:none;stroke:#2b3532}.bv-fid{fill:#0b7a66}" if B else ""))
    root_attrs = ['wb:version="0.2"', 'wb:units="um"', f'wb:design="{xe(design)}"']
    if gap is not None: root_attrs.append(f'wb:rule-wire-gap="{n(gap)}"')
    if edge is not None: root_attrs.append(f'wb:rule-edge-clear="{n(edge)}"')
    pxW = 1400
    body = "\n".join(o)
    # Sealed last, over everything above: see seal.py. A reader that finds it no longer matches knows the file was edited.
    return seal.stamp(f"""<?xml version='1.0' encoding='utf-8'?>
<!-- {xe(BR.credit)} -->
<svg xmlns="{SVGNS}" xmlns:wb="{WBNS}" xmlns:inkscape="{INKNS}" viewBox="{um(VX)} {um(VY)} {um(VW)} {um(VH)}" width="{pxW}" height="{num(js_round(pxW * VH / VW))}" {' '.join(root_attrs)}>
<title>Wire bond diagram: {xe(design)}</title>
<desc>A wire bond diagram in the {xe(BR.name)} format, v0.2: a true-scale drawing that is also the data. {xe(BR.credit)}</desc>
{svg_metadata(design)}
<style>{style}</style>
{body}
</svg>
""")
