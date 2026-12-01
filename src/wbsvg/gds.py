"""A GDSII reader: parse, flatten by layer, find bond pads, read labels, render artwork.

    lib = parse(open("die.gds", "rb").read())     # gunzip a .gds.gz first
    top = lib.tops[0]                             # the biggest top cell; lib.cells maps every cell by name
    cands = pad_candidates(lib, top, obj(minUm=30, maxUm=300))
    die = build_die(lib, top, obj(minUm=30, maxUm=300, peripheralOnly=True, corner="auto", dir="ccw",
                                  markRe=re.compile("ws_ip__(id|qrcode)", re.I), labelLayer="auto", removed=[]))
    die.pads                                      # mm, y down, origin at the die centre, as a KiCad footprint holds them
    art = render(lib, top, default_layers(lib, top), 1024)   # a wbsvg.raster.Raster

Geometry stays in the file's bytes; cells keep offsets into them, so a big chip stays cheap. This ports app/js/gds.js,
the bench's reader, function for function; the progress and cancel plumbing of its async functions is dropped.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import math
import re
import struct
from functools import cmp_to_key

from ._js import hypot, js_round, num, obj, to_number, truthy
from .raster import Raster

R = obj(HEADER=0x00, BGNLIB=0x01, LIBNAME=0x02, UNITS=0x03, ENDLIB=0x04, BGNSTR=0x05, STRNAME=0x06, ENDSTR=0x07,
        BOUNDARY=0x08, PATH=0x09, SREF=0x0a, AREF=0x0b, TEXT=0x0c, LAYER=0x0d, DATATYPE=0x0e, WIDTH=0x0f, XY=0x10,
        ENDEL=0x11, SNAME=0x12, COLROW=0x13, NODE=0x15, TEXTTYPE=0x16, STRING=0x19, STRANS=0x1a, MAG=0x1b,
        ANGLE=0x1c, BOX=0x2d, BOXTYPE=0x2e)

PAD_MIN_SCAN_UM, PAD_MAX_SCAN_UM = 10, 1000
INF = math.inf

_HB = struct.Struct(">HB").unpack_from
_I = struct.Struct(">i").unpack_from
_II = struct.Struct(">ii").unpack_from
_h = struct.Struct(">h").unpack_from
_hh = struct.Struct(">hh").unpack_from


def _ints(dv, o, n):
    "n big-endian int32s from offset o"
    return struct.unpack_from(">%di" % n, dv, o)


def _i32(v):
    "a number as an Int32Array stores it: truncated toward zero, wrapped to 32 bits"
    v = int(v)
    return ((v + 0x80000000) & 0xFFFFFFFF) - 0x80000000


def real8(dv, o):
    b0 = dv[o]
    sign = -1 if b0 & 0x80 else 1
    exp = (b0 & 0x7f) - 64
    m = 0.0
    for i in range(1, 8): m = m * 256 + dv[o + i]
    return 0 if m == 0 else sign * m * math.pow(16, exp - 14)


def ascii(dv, o, n):
    return bytes(dv[o:o + n]).replace(b"\x00", b"").decode("latin-1")


def ref_matrix(x, y, mag, angle, reflect):
    a = math.fmod(angle, 360)
    # exact cosines at right angles, so rectangles stay rectangles through deep hierarchy
    c = 1 if a == 0 else 0 if a in (90, 270, -90, -270) else -1 if a in (180, -180) else math.cos(a * math.pi / 180)
    s = 0 if a in (0, 180, -180) else 1 if a in (90, -270) else -1 if a in (270, -90) else math.sin(a * math.pi / 180)
    f = -1 if reflect else 1
    return [c * mag, s * mag, -s * mag * f, c * mag * f, x, y]


def compose(A, B):
    return [A[0] * B[0] + A[2] * B[1], A[1] * B[0] + A[3] * B[1], A[0] * B[2] + A[2] * B[3], A[1] * B[2] + A[3] * B[3],
            A[0] * B[4] + A[2] * B[5] + A[4], A[1] * B[4] + A[3] * B[5] + A[5]]


def box_through(m, x0, y0, x1, y1):
    X = (m[0] * x0 + m[2] * y0 + m[4], m[0] * x1 + m[2] * y0 + m[4], m[0] * x0 + m[2] * y1 + m[4], m[0] * x1 + m[2] * y1 + m[4])
    Y = (m[1] * x0 + m[3] * y0 + m[5], m[1] * x1 + m[3] * y0 + m[5], m[1] * x0 + m[3] * y1 + m[5], m[1] * x1 + m[3] * y1 + m[5])
    return [min(X), min(Y), max(X), max(Y)]


def parse(buffer):
    "a GDSII file's bytes as a library: lib.cells by name, lib.tops, lib.layers, and offsets into the bytes"
    dv = buffer if isinstance(buffer, bytes) else bytes(buffer)
    end = len(dv)
    if end < 4 or dv[2] != R.HEADER: raise ValueError("This is not a GDSII file: it has no HEADER record at the start.")
    lib = obj(buf=dv, dv=dv, name="", umPerDbu=0.001, cells={}, list=[], layers=[], layerIdx={})
    layers, layer_idx, cells, cell_list = lib["layers"], lib["layerIdx"], lib["cells"], lib["list"]
    by_pair = {}

    def layer_of(l, d):
        i = by_pair.get((l, d))
        if i is not None: return i
        k = f"{l}/{d}"
        i = layer_idx.get(k)
        if i is None:
            i = len(layers)
            layers.append(obj(key=k, layer=l, dt=d, idx=i))
            layer_idx[k] = i
        by_pair[(l, d)] = i
        return i

    def slot(cell, li):
        bins = cell["bins"]
        s = bins.get(li)
        if s is None:
            s = bins[li] = obj(polys=[], paths=[], texts=[])
        return s

    um = lib["umPerDbu"]

    def add_shape(cell, el, layer, dt, width, xy_off, xy_n):
        if not xy_n: return
        li = layer_of(layer, dt)
        s = slot(cell, li)
        v = _ints(dv, xy_off, 2 * xy_n)
        xs, ys = v[0::2], v[1::2]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        if el == PATH:
            s["paths"].extend((xy_off, xy_n, width))
            hw = abs(width) / 2
            x0 -= hw; y0 -= hw; x1 += hw; y1 += hw
        else:
            s["polys"].extend((xy_off, xy_n))
            wu, hu = (x1 - x0) * um, (y1 - y0) * um
            if (xy_n <= 17 and wu >= PAD_MIN_SCAN_UM and hu >= PAD_MIN_SCAN_UM and wu <= PAD_MAX_SCAN_UM
                    and hu <= PAD_MAX_SCAN_UM): cell["padBins"].add(li)
        if x0 < cell["x0"]: cell["x0"] = x0
        if y0 < cell["y0"]: cell["y0"] = y0
        if x1 > cell["x1"]: cell["x1"] = x1
        if y1 > cell["y1"]: cell["y1"] = y1

    BOUNDARY, PATH, SREF, AREF, TEXT, BOX, NODE = R.BOUNDARY, R.PATH, R.SREF, R.AREF, R.TEXT, R.BOX, R.NODE
    XY, LAYER, ENDEL, DATATYPE, TEXTTYPE, BOXTYPE = R.XY, R.LAYER, R.ENDEL, R.DATATYPE, R.TEXTTYPE, R.BOXTYPE
    STARTS = (BOUNDARY, PATH, SREF, AREF, TEXT, BOX)
    SHAPES = (BOUNDARY, PATH, BOX)
    cell = None
    el = layer = dt = width = xy_off = xy_n = 0
    sname, reflect, mag, angle, cols, rows, txt = "", False, 1, 0, 0, 0, ""
    p = 0
    while p + 4 <= end:
        ln, typ = _HB(dv, p)
        if ln < 4: break                     # null padding after ENDLIB
        o, n = p + 4, ln - 4
        if typ == XY:
            # A polygon over the 8191-point record limit continues in another XY record; each part is kept as its own shape.
            if xy_n and el in SHAPES: add_shape(cell, el, layer, dt, width, xy_off, xy_n)
            xy_off, xy_n = o, n >> 3
        elif typ == LAYER: layer = _h(dv, o)[0]
        elif typ == DATATYPE or typ == TEXTTYPE or typ == BOXTYPE: dt = _h(dv, o)[0]
        elif typ in STARTS:
            el = typ; layer = dt = width = xy_n = xy_off = 0; sname = ""; reflect = False; mag = 1; angle = 0
            cols = rows = 0; txt = ""
        elif typ == ENDEL:
            if cell is not None:
                if el in SHAPES: add_shape(cell, el, layer, dt, width, xy_off, xy_n)
                elif el == TEXT and xy_n:
                    x, y = _II(dv, xy_off)
                    slot(cell, layer_of(layer, dt))["texts"].append(obj(s=txt, x=x, y=y))
                elif el == SREF and xy_n:
                    x, y = _II(dv, xy_off)
                    cell["refs"].append(obj(name=sname, m=ref_matrix(x, y, mag, angle, reflect), cols=0))
                elif el == AREF and xy_n >= 3:
                    x, y, x1, y1, x2, y2 = _ints(dv, xy_off, 6)
                    cell["refs"].append(obj(name=sname, m=ref_matrix(x, y, mag, angle, reflect), cols=cols, rows=rows,
                                            ax=(x1 - x) / (cols or 1), ay=(y1 - y) / (cols or 1),
                                            bx=(x2 - x) / (rows or 1), by=(y2 - y) / (rows or 1)))
                el = 0
        elif typ == R.WIDTH: width = _I(dv, o)[0]
        elif typ == R.STRING: txt = ascii(dv, o, n)
        elif typ == R.SNAME: sname = ascii(dv, o, n)
        elif typ == R.STRANS: reflect = bool(dv[o] & 0x80)
        elif typ == R.MAG: mag = real8(dv, o)
        elif typ == R.ANGLE: angle = real8(dv, o)
        elif typ == R.COLROW: cols, rows = _hh(dv, o)
        elif typ == NODE: el = NODE
        elif typ == R.BGNSTR:
            cell = obj(name="", refs=[], bins={}, padBins=set(), x0=INF, y0=INF, x1=-INF, y1=-INF, referenced=False)
        elif typ == R.STRNAME:
            cell["name"] = ascii(dv, o, n)
            cells[cell["name"]] = cell
            cell_list.append(cell)
        elif typ == R.ENDSTR: cell = None
        elif typ == R.LIBNAME: lib["name"] = ascii(dv, o, n)
        elif typ == R.UNITS: um = lib["umPerDbu"] = real8(dv, o + 8) * 1e6
        elif typ == R.ENDLIB:
            p = end
            continue
        p += ln
    finish(lib)
    return lib


def finish(lib):
    "Resolve references and compute, per cell: bounding box, which layers its subtree holds, and flattened shape counts."
    N = len(lib["layers"])
    cells = lib["cells"]
    for c in lib["list"]:
        for r in c["refs"]:
            r["cell"] = cells.get(r["name"])
            if r["cell"] is not None: r["cell"]["referenced"] = True
        c["refs"] = [r for r in c["refs"] if r["cell"] is not None]
    FLAG_SHAPE, FLAG_TEXT, FLAG_PAD = 1, 2, 4

    def visit(c, depth):
        if "sub" in c: return
        if depth > 64: raise ValueError("GDS hierarchy is deeper than 64 levels, or it references itself.")
        sub = c["sub"] = bytearray(N)
        count = c["count"] = [0.0] * N
        for li, s in c["bins"].items():
            if s["polys"] or s["paths"]: sub[li] |= FLAG_SHAPE
            if s["texts"]: sub[li] |= FLAG_TEXT
            count[li] += len(s["polys"]) / 2 + len(s["paths"]) / 3
        for li in c["padBins"]: sub[li] |= FLAG_PAD
        # The layer flags and counts are merged once per distinct child, with its instances summed: the counts are
        # whole numbers, so this gives exactly the per-instance sums, without a pass over every layer per instance.
        per = {}
        for r in c["refs"]:
            ch = r["cell"]
            visit(ch, depth + 1)
            k = r["cols"] * r["rows"] if r["cols"] else 1
            e = per.get(id(ch))
            if e is None: per[id(ch)] = [ch, k]
            else: e[1] += k
            if ch["x0"] == INF: continue
            b = box_through(r["m"], ch["x0"], ch["y0"], ch["x1"], ch["y1"])
            if r["cols"]:
                cl, rw = r["cols"], r["rows"]
                dx = (0, (cl - 1) * r["ax"], (rw - 1) * r["bx"], (cl - 1) * r["ax"] + (rw - 1) * r["bx"])
                dy = (0, (cl - 1) * r["ay"], (rw - 1) * r["by"], (cl - 1) * r["ay"] + (rw - 1) * r["by"])
            else: dx = dy = (0,)
            c["x0"] = min(c["x0"], b[0] + min(dx)); c["x1"] = max(c["x1"], b[2] + max(dx))
            c["y0"] = min(c["y0"], b[1] + min(dy)); c["y1"] = max(c["y1"], b[3] + max(dy))
        for ch, k in per.values():
            cs, cc = ch["sub"], ch["count"]
            for i in range(N):
                if cs[i]: sub[i] |= cs[i]
                if cc[i]: count[i] += cc[i] * k

    for c in lib["list"]: visit(c, 0)
    lib["FLAG"] = obj(SHAPE=FLAG_SHAPE, TEXT=FLAG_TEXT, PAD=FLAG_PAD)
    lib["tops"] = sorted((c for c in lib["list"] if not c["referenced"] and c["x0"] != INF), key=lambda c: -area(c))
    if not lib["tops"]: raise ValueError("The GDS has no top cell holding geometry.")
    # cell choice: top cells first, then the biggest others, so a die can be picked out of a reticle
    rest = sorted((c for c in lib["list"] if c["referenced"] and c["x0"] != INF), key=lambda c: -area(c))[:40]
    lib["choices"] = lib["tops"] + rest


def area(c):
    return (c["x1"] - c["x0"]) * (c["y1"] - c["y0"])


def walk(top, m0, enter):
    "Depth-first over instances with an explicit stack. enter(cell, m) returns False to skip a subtree."
    if not enter(top, m0): return True
    st = [[top, m0, 0, 0, 0]]               # cell, matrix, ref index, column, row
    while st:
        f = st[-1]
        refs = f[0]["refs"]
        if f[2] >= len(refs):
            st.pop()
            continue
        R0 = refs[f[2]]
        cols = R0["cols"]
        if cols:
            M = list(R0["m"])
            M[4] += f[3] * R0["ax"] + f[4] * R0["bx"]
            M[5] += f[3] * R0["ay"] + f[4] * R0["by"]
            mm = compose(f[1], M)
            f[3] += 1
            if f[3] >= cols:
                f[3] = 0
                f[4] += 1
                if f[4] >= R0["rows"]:
                    f[4] = 0
                    f[2] += 1
        else:
            A, B = f[1], R0["m"]
            mm = [A[0] * B[0] + A[2] * B[1], A[1] * B[0] + A[3] * B[1], A[0] * B[2] + A[2] * B[3],
                  A[1] * B[2] + A[3] * B[3], A[0] * B[4] + A[2] * B[5] + A[4], A[1] * B[4] + A[3] * B[5] + A[5]]
            f[2] += 1
        ch = R0["cell"]
        if enter(ch, mm) and ch["refs"] and len(st) < 64: st.append([ch, mm, 0, 0, 0])
    return True


IDENT = [1, 0, 0, 1, 0, 0]


def pad_boxes(lib, top, li):
    "Flattened bounding boxes of pad-sized shapes on one layer, in dbu."
    out, seen, um, dv = [], set(), lib["umPerDbu"], lib["dv"]
    lo, hi = PAD_MIN_SCAN_UM / um, PAD_MAX_SCAN_UM / um
    PAD = lib["FLAG"]["PAD"]

    def enter(cell, m):
        if not (cell["sub"][li] & PAD) or len(out) > 20000: return False
        if li not in cell["padBins"]: return True
        polys = cell["bins"][li]["polys"]
        for k in range(0, len(polys), 2):
            off, n = polys[k], polys[k + 1]
            if n > 17: continue
            v = _ints(dv, off, 2 * n)
            xs, ys = v[0::2], v[1::2]
            x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
            if x1 - x0 < lo or y1 - y0 < lo or x1 - x0 > hi or y1 - y0 > hi: continue
            b = box_through(m, x0, y0, x1, y1)
            key = tuple(math.floor(x + 0.5) for x in b)
            if key not in seen:
                seen.add(key)
                out.append(b)
        return True

    walk(top, IDENT, enter)
    return out


def side_of(b, box):
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    d = {"B": cy - box["y0"], "R": box["x1"] - cx, "T": box["y1"] - cy, "L": cx - box["x0"]}
    k = "B"
    for s in "RTL":
        if d[s] < d[k]: k = s
    return [k, d[k]]


def peripheral(b, box, um):
    return side_of(b, box)[1] <= 2 * max(b[2] - b[0], b[3] - b[1])


def _cand_order(a, b):
    v = b["score"] - a["score"]
    if truthy(v): return v
    v = a["mean"] - b["mean"]
    if truthy(v): return v
    return (1 if a["dt"] else 0) - (1 if b["dt"] else 0)


def pad_candidates(lib, top, opts):
    """Rank layers by how regular their edge boxes are. Real bond pads are nearly all one size, while top metal around
    the edge mixes pads with power straps. Ties go to the smaller box, because a passivation opening is what a bond
    lands on and the metal under it is bigger."""
    opts = obj(opts)
    um, out = lib["umPerDbu"], []
    box = obj(x0=top["x0"], y0=top["y0"], x1=top["x1"], y1=top["y1"])
    PAD = lib["FLAG"]["PAD"]
    for L in lib["layers"]:
        if not (top["sub"][L["idx"]] & PAD): continue
        all_ = pad_boxes(lib, top, L["idx"])
        sized = []
        for b in all_:
            w, h = (b[2] - b[0]) * um, (b[3] - b[1]) * um
            if w >= opts.minUm and h >= opts.minUm and w <= opts.maxUm and h <= opts.maxUm: sized.append(b)
        edge = [b for b in sized if peripheral(b, box, um)]
        if not edge: continue
        tally = {}
        for b in edge:
            a, c = js_round((b[2] - b[0]) * um), js_round((b[3] - b[1]) * um)
            k = num(min(a, c)) + "×" + num(max(a, c))
            tally[k] = tally.get(k, 0) + 1
        modal, size = 0, ""
        for k, v in tally.items():
            if v > modal: modal, size = v, k
        tot = 0
        for b in edge: tot = tot + (b[2] - b[0]) * um
        mean = tot / len(edge)
        out.append(obj(key=L["key"], idx=L["idx"], dt=L["dt"], boxes=all_, count=len(edge), mean=mean, size=size,
                       modal=modal, score=modal * modal / len(edge)))
    # a drawing layer beats a pin or label datatype holding the same boxes
    out.sort(key=cmp_to_key(_cand_order))
    return out


_VIA = re.compile(r"^VIA|fd_")


def find_mark(lib, top, rx):
    "Corner of a marker cell (QR by default), searching three levels down. rx is a compiled pattern, or its text."
    if isinstance(rx, str): rx = re.compile(rx, re.I)
    hit = None

    def go(cell, m, d):
        nonlocal hit
        for r in cell["refs"]:
            if hit: return
            mm = compose(m, r["m"])
            rc = r["cell"]
            if rx.search(rc["name"]):
                hit = obj(name=rc["name"], box=box_through(mm, rc["x0"], rc["y0"], rc["x1"], rc["y1"]))
                return
            if d and rc["refs"] and len(rc["refs"]) < 4000 and not _VIA.search(rc["name"]): go(rc, mm, d - 1)

    go(top, IDENT, 3)
    if not hit: return None
    cx, cy = (hit.box[0] + hit.box[2]) / 2, (hit.box[1] + hit.box[3]) / 2
    hit.corner = ("B" if cy < (top["y0"] + top["y1"]) / 2 else "T") + ("L" if cx < (top["x0"] + top["x1"]) / 2 else "R")
    return hit


GENERIC = {"PAD", "pad", "Pad", "BOND", "bond"}


def labels_on_pads(lib, top, boxes):
    hits = [{} for _ in boxes]               # per pad: label -> layer key
    layers = {}
    box = top
    margin = max([max(b[2] - b[0], b[3] - b[1]) for b in boxes] + [0]) * 3
    TEXT = lib["FLAG"]["TEXT"]
    bx0, by0, bx1, by1 = box["x0"] + margin, box["y0"] + margin, box["x1"] - margin, box["y1"] - margin
    for L in lib["layers"]:
        li = L["idx"]
        if not (top["sub"][li] & TEXT): continue
        on_pads = 0

        def enter(cell, m):
            nonlocal on_pads
            if not (cell["sub"][li] & TEXT): return False
            s = cell["bins"].get(li)
            if s is None or not s["texts"]: return True
            for t in s["texts"]:
                tx, ty = t["x"], t["y"]
                x, y = m[0] * tx + m[2] * ty + m[4], m[1] * tx + m[3] * ty + m[5]
                if bx0 < x < bx1 and by0 < y < by1: continue
                for i, b in enumerate(boxes):
                    if b[0] <= x <= b[2] and b[1] <= y <= b[3]:
                        hits[i][t["s"]] = L["key"]
                        on_pads += 1
                        break
            return True

        walk(top, IDENT, enter)
        if on_pads: layers[L["key"]] = on_pads
    return obj(hits=hits, layers=layers)


def best_label(map, only):
    names = [s for s in map if s not in GENERIC and (not only or map[s] == only)]
    if not names: return None
    names.sort(key=lambda a: (0 if "[" in a else 1, -len(a)))
    return names[0]


def ring_order(items, corner, dir, first_key=None):
    """Pad numbering: start at pin 1 and walk the ring. Order is counter-clockwise from the bottom-left of the bottom
    edge, then rotated and possibly reversed. An explicit first pad overrides the corner."""
    groups = {"B": [], "R": [], "T": [], "L": []}
    for q in items: groups[q["side"]].append(q)
    groups["B"].sort(key=lambda q: q["cx"]); groups["R"].sort(key=lambda q: q["cy"])
    groups["T"].sort(key=lambda q: -q["cx"]); groups["L"].sort(key=lambda q: -q["cy"])
    ccw = groups["B"] + groups["R"] + groups["T"] + groups["L"]
    if not ccw: return ccw
    lst = ccw[::-1] if dir == "cw" else ccw
    start = 0
    if first_key is not None:
        i = next((i for i, q in enumerate(lst) if q["key"] == first_key), -1)
        if i >= 0: start = i
    else:
        seq = {"BL": "L", "TL": "T", "TR": "R", "BR": "B"} if dir == "cw" else {"BL": "B", "BR": "R", "TR": "T", "TL": "L"}
        # the side leaving this corner in walking direction, falling back to the next populated side
        order = ["L", "T", "R", "B"] if dir == "cw" else ["B", "R", "T", "L"]
        first = seq.get(corner) or order[0]
        for k in range(4):
            side = order[(order.index(first) + k) % 4]
            i = next((i for i, q in enumerate(lst) if q["side"] == side), -1)
            if i >= 0:
                start = i
                break
    return lst[start:] + lst[:start]


_LABEL_NUM = re.compile(r"([0-9]+):([^\n\r\u2028\u2029]+)\Z")       # /^(\d+):(.+)$/, as JavaScript reads it


def build_die(lib, top, opts):
    """The die model every other part of the app uses: outline and pads in millimetres, y down, origin at the die
    centre, exactly as a KiCad footprint would hold them. opts.markRe is a compiled pattern (re.I), or None."""
    opts = obj(opts)
    um = lib["umPerDbu"]
    box = obj(x0=top["x0"], y0=top["y0"], x1=top["x1"], y1=top["y1"])
    W, H = (box.x1 - box.x0) * um / 1000, (box.y1 - box.y0) * um / 1000
    cands = opts.candidates if truthy(opts.candidates) else pad_candidates(lib, top, opts)
    chosen = next((c for c in cands if c["key"] == opts.padLayer), None) or (cands[0] if cands else None)
    mark = find_mark(lib, top, opts.markRe) if opts.markRe else None
    notes = []
    boxes = chosen["boxes"] if chosen else []
    dropped = obj(size=0, internal=0)
    kept = []
    for b in boxes:
        w, h = (b[2] - b[0]) * um, (b[3] - b[1]) * um
        if w >= opts.minUm and h >= opts.minUm and w <= opts.maxUm and h <= opts.maxUm: kept.append(b)
        else: dropped.size += 1
    boxes = kept
    if opts.peripheralOnly:
        n0 = len(boxes)
        boxes = [b for b in boxes if peripheral(b, box, um)]
        dropped.internal = n0 - len(boxes)
    lop = labels_on_pads(lib, top, boxes)
    hits, label_layers = lop.hits, lop.layers
    only = opts.labelLayer if truthy(opts.labelLayer) and opts.labelLayer != "auto" else None
    removed = opts.removed or []
    items = []
    for i, b in enumerate(boxes):
        side = side_of(b, box)[0]
        key = ",".join(num(js_round(v)) for v in (b[0], b[1]))
        raw = best_label(hits[i], only)
        m = _LABEL_NUM.match(raw) if raw else None
        q = obj(key=key, side=side, b=b, cx=(b[0] + b[2]) / 2, cy=(b[1] + b[3]) / 2, net=m.group(2) if m else raw,
                labelNum=to_number(m.group(1)) if m else None)
        if q.key not in removed: items.append(q)

    with_num = (len(items) and all(q.labelNum is not None for q in items)
                and len({q.labelNum for q in items}) == len(items))
    corner = opts.corner
    if corner == "labels": corner, corner_source = "BL", "labels"
    elif corner == "auto":
        if with_num: corner_source = "labels"
        elif mark: corner, corner_source = mark.corner, "mark"
        else: corner, corner_source = "BL", "assumed"
    else: corner_source = "set"
    if corner_source == "labels" and with_num: ordered = sorted(items, key=lambda q: q.labelNum)
    else: ordered = ring_order(items, corner, opts.dir, opts.firstKey)
    pads = []
    for i, q in enumerate(ordered):
        b = q.b
        pads.append(obj(
            num=num(q.labelNum) if corner_source == "labels" and with_num else str(i + 1), key=q.key, side=q.side,
            x=((b[0] + b[2]) / 2 - box.x0) * um / 1000 - W / 2,
            y=-(((b[1] + b[3]) / 2 - box.y0) * um / 1000 - H / 2),
            w=(b[2] - b[0]) * um / 1000, h=(b[3] - b[1]) * um / 1000, net=q.net if truthy(q.net) else None))
    if not chosen: notes.append("No layer holds pad-sized shapes around the die edge. Check the size limits.")
    counts = obj(B=0, R=0, T=0, L=0)
    for p in pads: counts[p.side] += 1
    return obj(
        source="gds", name=top["name"], x0=-W / 2, y0=-H / 2, x1=W / 2, y1=H / 2, pads=pads, gfx=[],
        info=obj(cell=top["name"], padLayer=chosen["key"] if chosen else None,
                 candidates=[obj(key=c["key"], count=c["count"], mean=c["mean"], size=c["size"], modal=c["modal"])
                             for c in cands],
                 corner=corner, cornerSource=corner_source, dir=opts.dir,
                 mark=obj(name=mark.name, corner=mark.corner) if mark else None,
                 netsFound=sum(1 for p in pads if p.net),
                 labelLayers=[obj(key=k, n=n) for k, n in label_layers.items()], dropped=dropped, counts=counts,
                 umPerDbu=um, notes=notes),
        candidatesRaw=cands,
    )


# ---- artwork ----
KNOWN = {"34/0": "#4f9fd8", "36/0": "#768ae5", "42/0": "#a184e6", "46/0": "#c76fb6", "81/0": "#4fb79d",
         "53/0": "#b7d36a", "37/0": "#e0ae4a", "35/0": "#5d7fa0", "38/0": "#6f6fb5", "40/0": "#8a6fc0",
         "41/0": "#8a6fc0", "18/0": "#a0a05a", "30/0": "#d06a5a", "33/0": "#607a8a"}


def layer_colour(key, i):
    if key in KNOWN: return KNOWN[key]
    return "hsl(" + str((i * 47) % 360) + " 55% 62%)"


def default_layers(lib, top):
    """Which layers to paint first. Metals show a die best, and bottom-of-stack layers mostly hide under them. GF180
    layers are named directly; anything else gets its layers with the most drawn shapes, up to a budget."""
    count = top["count"]
    present = [L for L in lib["layers"] if count[L["idx"]] > 0]
    keys = {L["key"] for L in present}
    gf = [k for k in ["34/0", "36/0", "42/0", "46/0", "81/0", "53/0", "37/0"] if k in keys]
    if len(gf) >= 4: on = set(gf)
    else:
        # 0/0 with a handful of shapes is a boundary drawn round the die, not artwork: painted, it floods the whole die.
        small = sorted((L for L in present if count[L["idx"]] < 3e6 and not (L["key"] == "0/0" and count[L["idx"]] <= 4)),
                       key=lambda L: -L["layer"])[:8]
        on = {L["key"] for L in small}
    ls = lib["layers"]
    return sorted((obj(key=L["key"], idx=L["idx"], count=count[L["idx"]], colour=layer_colour(L["key"], i),
                       on=L["key"] in on) for i, L in enumerate(present)),
                  key=lambda a: (ls[a["idx"]]["layer"], ls[a["idx"]]["dt"]))


def bin_geometry(lib, bin):
    """Rasterise straight into one byte mask per layer, then blend the masks. Most shapes are small rectangles, and
    writing those straight into the mask is far cheaper than scanning polygons. This splits a bin into its rectangles
    (bin.rects, x0 y0 x1 y1 flat) and its other polygons (bin.others, x y flat), once."""
    if "rects" in bin: return
    dv, polys, rects, others = lib["dv"], bin["polys"], [], []
    for k in range(0, len(polys), 2):
        o, n = polys[k], polys[k + 1]
        if n > 1:
            v = _ints(dv, o, 2 * n)
            if v[0] == v[2 * n - 2] and v[1] == v[2 * n - 1]: n -= 1
        if n < 3: continue
        v = _ints(dv, o, 2 * n)
        if n == 4:
            x0, y0, x1, y1, x2, y2, x3, y3 = v
            if (x0 == x1 and y1 == y2 and x2 == x3 and y3 == y0) or (y0 == y1 and x1 == x2 and y2 == y3 and x3 == x0):
                rects.extend((min(x0, x2), min(y0, y2), max(x0, x2), max(y0, y2)))
                continue
        others.append(list(v))
    paths = bin["paths"]
    for k in range(0, len(paths), 3):
        n, hw = paths[k + 1], abs(paths[k + 2]) / 2
        v = _ints(dv, paths[k], 2 * n)
        x0, y0 = v[0], v[1]
        for i in range(1, n):
            x1, y1 = v[2 * i], v[2 * i + 1]
            if x0 == x1: rects.extend((_i32(x0 - hw), _i32(min(y0, y1)), _i32(x0 + hw), _i32(max(y0, y1))))
            elif y0 == y1: rects.extend((_i32(min(x0, x1)), _i32(y0 - hw), _i32(max(x0, x1)), _i32(y0 + hw)))
            else:
                dx, dy = x1 - x0, y1 - y0
                l = hypot(dx, dy)
                nx, ny = -dy / l * hw, dx / l * hw
                others.append([_i32(t) for t in (x0 + nx, y0 + ny, x1 + nx, y1 + ny, x1 - nx, y1 - ny, x0 - nx, y0 - ny)])
            x0, y0 = x1, y1
    bin["rects"] = rects
    bin["others"] = others


def fill_poly(mask, pw, ph, P, a, b, c, d, e, f):
    n = len(P) // 2
    X = [a * P[2 * i] + c * P[2 * i + 1] + e for i in range(n)]
    Y = [b * P[2 * i] + d * P[2 * i + 1] + f for i in range(n)]
    minx, maxx, miny, maxy = min(X), max(X), min(Y), max(Y)
    if maxx - minx < 0.3 and maxy - miny < 0.3: return
    r0, r1 = max(0, math.floor(miny)), min(ph - 1, math.ceil(maxy))
    if maxy - miny < 1.5 or maxx - minx < 1.5:
        # too small to scan: its bounding box is the right pixels at this scale
        c0, c1 = max(0, math.floor(minx)), min(pw, math.ceil(maxx))
        if c1 > c0:
            seg = b"\x01" * (c1 - c0)
            for r in range(r0, min(ph, math.ceil(maxy))): mask[r * pw + c0:r * pw + c1] = seg
        return
    edges = [(Y[i], Y[i - 1], X[i], X[i - 1]) for i in range(n)]      # i and j = i - 1, wrapping to the last
    for r in range(r0, r1 + 1):
        yc = r + 0.5
        xs = [x0 + (yc - y0) / (y1 - y0) * (x1 - x0) for y0, y1, x0, x1 in edges
              if (y0 <= yc < y1) or (y1 <= yc < y0)]
        xs.sort()
        row = r * pw
        for k in range(0, len(xs) - 1, 2):
            ra = math.floor(xs[k] + 0.5)
            c0, c1 = max(0, ra), min(pw, max(math.floor(xs[k + 1] + 0.5), ra + 1))
            if c1 > c0: mask[row + c0:row + c1] = b"\x01" * (c1 - c0)


def _calc_hue(t1, t2, h):
    if h < 0.0: h += 6.0
    elif h >= 6.0: h -= 6.0
    if h < 1.0: return t1 + (t2 - t1) * h
    if h < 3.0: return t2
    if h < 4.0: return t1 + (t2 - t1) * (4.0 - h)
    return t1


def _c_round(v):
    "C's round: halves away from zero"
    return int(math.floor(v + 0.5)) if v >= 0 else -int(math.floor(-v + 0.5))


_HSL = re.compile(r"hsla?\(\s*([-+0-9.e]+)(?:deg)?[\s,]+([-+0-9.e]+)%[\s,]+([-+0-9.e]+)%\s*(?:[,/][^)]*)?\)", re.I)


def parse_colour(c):
    """[r, g, b] for a colour, as a canvas normalises its fillStyle: #rgb, #rrggbb, or hsl() as layer_colour writes it,
    turned into 8-bit RGB the way Chromium does (hue in sixths, each channel rounded half away from zero)."""
    c = c.strip()
    if c.startswith("#"):
        h = c[1:]
        if len(h) in (3, 4): h = "".join(ch * 2 for ch in h[:3])
        return [int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)]
    m = _HSL.fullmatch(c)
    if not m: raise ValueError("Can't read the colour " + repr(c))
    hue = (float(m.group(1)) % 360) / 60
    sat = min(1.0, max(0.0, float(m.group(2)) / 100))
    light = min(1.0, max(0.0, float(m.group(3)) / 100))
    if not sat:
        ld = _c_round(light * 255.0)
        return [ld, ld, ld]
    t2 = light * (1.0 + sat) if light <= 0.5 else light + sat - light * sat
    t1 = 2.0 * light - t2
    return [_c_round(_calc_hue(t1, t2, hue + 2.0) * 255.0), _c_round(_calc_hue(t1, t2, hue) * 255.0),
            _c_round(_calc_hue(t1, t2, hue - 2.0) * 255.0)]


def _blend_table(cv, al, be):
    "what a Uint8ClampedArray stores for cv * al + v * be, for each v: clamped, rounded half to even"
    return bytes(min(255, max(0, round(cv * al + v * be))) for v in range(256))


_MASK_FF = bytes([0] + [255] * 255)


def _fill_rects(mask, pw, ph, ones, Rr, m):
    "a bin's rectangles into the mask, through matrix m, each snapped to whole pixels"
    a, b, c, d, e, f = m
    fl = math.floor
    it = iter(Rr)
    if (b == 0 and c == 0) or (a == 0 and d == 0):
        # a right-angle matrix: each corner's u and v come from one coordinate (the zero terms add nothing)
        swap = not (b == 0 and c == 0)
        A, D = (c, b) if swap else (a, d)
        for s0, t0, s1, t1 in zip(it, it, it, it):
            if swap: s0, t0, s1, t1 = t0, s0, t1, s1
            p0, p1, q0, q1 = A * s0 + e, A * s1 + e, D * t0 + f, D * t1 + f
            if p0 < p1: u0, u1 = p0, p1
            else: u0, u1 = p1, p0
            if q0 < q1: v0, v1 = q0, q1
            else: v0, v1 = q1, q0
            if u1 - u0 < 0.3 and v1 - v0 < 0.3: continue
            c0, c1, r0, r1 = fl(u0 + 0.5), fl(u1 + 0.5), fl(v0 + 0.5), fl(v1 + 0.5)
            if c1 == c0: c1 += 1
            if r1 == r0: r1 += 1
            if c0 < 0: c0 = 0
            if r0 < 0: r0 = 0
            if c1 > pw: c1 = pw
            if r1 > ph: r1 = ph
            if c1 <= c0 or r1 <= r0: continue
            w = c1 - c0
            if w == pw: mask[r0 * pw:r1 * pw] = b"\x01" * ((r1 - r0) * pw)
            else:
                seg = ones[:w]
                for row in range(r0 * pw + c0, r1 * pw + c0, pw): mask[row:row + w] = seg
        return
    for x0, y0, x1, y1 in zip(it, it, it, it):
        u0, v0, u1, v1 = box_through(m, x0, y0, x1, y1)
        if u1 - u0 < 0.3 and v1 - v0 < 0.3: continue
        c0, c1, r0, r1 = fl(u0 + 0.5), fl(u1 + 0.5), fl(v0 + 0.5), fl(v1 + 0.5)
        if c1 == c0: c1 += 1
        if r1 == r0: r1 += 1
        if c0 < 0: c0 = 0
        if r0 < 0: r0 = 0
        if c1 > pw: c1 = pw
        if r1 > ph: r1 = ph
        if c1 <= c0 or r1 <= r0: continue
        seg = ones[:c1 - c0]
        for row in range(r0 * pw + c0, r1 * pw + c0, pw): mask[row:row + c1 - c0] = seg


def render(lib, top, layers, max_px):
    """The die's artwork, max_px on its longer side, as a Raster: the layers with .on painted in order over a dark
    ground. Each layer is rasterised straight into a byte mask, then the masks are blended; the bench's canvas becomes
    a wbsvg.raster.Raster. The bench walks the hierarchy once per layer; here one walk fills every layer's mask, which
    reaches the same instances for each layer (the skip tests don't depend on the layer, past whether it's present)."""
    bw, bh = top["x1"] - top["x0"], top["y1"] - top["y0"]
    s = max_px / max(bw, bh)
    pw, ph = int(max(1, js_round(bw * s))), int(max(1, js_round(bh * s)))
    npx = pw * ph
    rgba = bytearray(b"\x16\x21\x1f\xff" * npx)
    on = [l for l in layers if l["on"]]
    FLAG = lib["FLAG"]["SHAPE"]
    lis = [L["idx"] for L in on]
    masks = [bytearray(npx) for _ in on]
    ones = memoryview(b"\x01" * pw)

    def enter(cell, m):
        sub = cell["sub"]
        if not any(sub[li] & FLAG for li in lis): return False
        a, b, c, d, e, f = m
        cx0, cy0, cx1, cy1 = cell["x0"], cell["y0"], cell["x1"], cell["y1"]
        X0, X1, X2, X3 = a * cx0 + c * cy0 + e, a * cx1 + c * cy0 + e, a * cx0 + c * cy1 + e, a * cx1 + c * cy1 + e
        Y0, Y1, Y2, Y3 = b * cx0 + d * cy0 + f, b * cx1 + d * cy0 + f, b * cx0 + d * cy1 + f, b * cx1 + d * cy1 + f
        u0, u1, v0, v1 = min(X0, X1, X2, X3), max(X0, X1, X2, X3), min(Y0, Y1, Y2, Y3), max(Y0, Y1, Y2, Y3)
        if (u1 - u0 < 0.5 and v1 - v0 < 0.5) or u1 < 0 or v1 < 0 or u0 > pw or v0 > ph: return False
        bins = cell["bins"]
        for k, li in enumerate(lis):
            bin = bins.get(li)
            if bin is None: continue
            if "rects" not in bin: bin_geometry(lib, bin)
            if bin["rects"]: _fill_rects(masks[k], pw, ph, ones, bin["rects"], m)
            for P in bin["others"]: fill_poly(masks[k], pw, ph, P, a, b, c, d, e, f)
        return True

    walk(top, [s, 0, 0, -s, -top["x0"] * s, top["y1"] * s], enter)
    for L, mask in zip(on, masks):
        cr, cg, cb = parse_colour(L["colour"])
        al = 0.9 if L["key"] == "37/0" else 0.62
        be = 1 - al
        # the blend, a channel at a time: each channel's new value from a table, kept where the mask is set
        M = int.from_bytes(mask.translate(_MASK_FF), "little")
        if not M: continue
        keep = ~M
        for ch, cv in enumerate((cr, cg, cb)):
            old = rgba[ch::4]
            new = old.translate(_blend_table(cv, al, be))
            v = (int.from_bytes(new, "little") & M) | (int.from_bytes(old, "little") & keep)
            rgba[ch::4] = v.to_bytes(npx, "little")
    return Raster(pw, ph, rgba)
