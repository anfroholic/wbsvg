"""The Wire Bond Bench without its page: load a board and die, let it pair and place them as the app would, and
write what the app's export menu writes. `wbsvg build` and `wbsvg kit` are made of this.

    b = Bench()
    b.load("board.kicad_pcb")              # or a .kicad_mod, a .gds or .gds.gz, a .kicad_pro or .kicad_sch beside it
    b.load("die.gds")                      # the die goes where the board says, or where the app would put it
    b.add_die(); b.load("ram.gds")         # another die, beside the first
    b.S                                    # the session, as in the app: S.dies, S.wires, S.lands, ...
    b.checks()                             # the design rule checks, as the app's Checks tab lists them
    b.files("board", "wbsvg", "kit")       # {file name: text or bytes}, named as the app names them

This is the part of app/js/app.js that isn't drawing: loading (readFiles, setSubstrate, tryDieInBoard, loadGds,
useFootprintDie), the derived state (refreshLands, applyMarkRoles), pairing and placing (computeRegimes,
applyRegime, pickRegime, regenWires, placeDies, afterSources) and the export menu (exporters, manifest).
Each method keeps the name of the function it ports. What the app shows as a toast is kept in b.notes.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import gzip
import json
import math
import os
import re

from . import gds as G, kicad as K, model as M
from ._js import Obj, hypot, natural_key, obj, to_fixed, to_number, truthy
from .session import new_session, new_slot, with_die

GDS_EXT = ("gds", "gds2", "gdsii", "gz", "gds.gz")


def ext_of(name: str) -> str:
    n = name.lower()
    if n.endswith(".gds.gz") or n.endswith(".gds2.gz"): return "gds.gz"
    return n.rsplit(".", 1)[-1]


def _js_fixed_num(x, d):
    "+x.toFixed(d), as a number again"
    return float(to_fixed(x, d))


def board_bounds(board):
    """[x0, y0, x1, y1] of a board in mm, as view.js buildBoardPaths sets substrate.bounds: the extent of its Edge.Cuts
    outline, or with none, of every footprint's pads. None for nothing at all."""
    b = None

    def grow(x, y):
        nonlocal b
        if b is None: b = [x, y, x, y]
        else:
            if x < b[0]: b[0] = x
            if y < b[1]: b[1] = y
            if x > b[2]: b[2] = x
            if y > b[3]: b[3] = y

    for g in board.gfx or []:
        if g.layer == "Edge.Cuts" and g.pts:
            for i in range(0, len(g.pts) - 1, 2): grow(g.pts[i], g.pts[i + 1])
    if b is None:
        for fp in board.fps or []:
            for p in fp.pads: grow(p.x, p.y)
    return b


class Bench:
    def __init__(self):
        self.S = new_session()
        self.regimes: dict = {}
        self.notes: list[tuple[str, str]] = []     # (kind, message), kind '' for information, 'warn' or 'err'

    def note(self, msg: str, kind: str = ""):
        self.notes.append((kind, msg))

    # ---- the selected die's GDS, as app.js's gds object ----
    @property
    def gds(self) -> Obj:
        return M.active_die(self.S).gds

    def placed_dies(self):
        return M.placed_dies(self.S)

    def many_dies(self) -> bool:
        return len(self.placed_dies()) > 1

    def slot(self) -> Obj:
        return M.active_die(self.S)

    def next_die_id(self) -> str:
        S = self.S
        taken = {d.id for d in S.dies}
        if S.substrate and S.substrate.board:
            for f in S.substrate.board.fps:
                if f.wbKind != "die": taken.add(f.ref)
        k = 1
        while f"D{k}" in taken: k += 1
        return f"D{k}"

    def carry_stack(self, d, was):
        "keep whatever sits on a die where it is relative to that die, through a move or a turn"
        S, now = self.S, d.place
        if was.x == now.x and was.y == now.y and was.rot == now.rot: return
        for o in M.stacked_on(S, d):
            x, y = M.die_to_board(now, *M.board_to_die(was, o.place.x, o.place.y))
            o.place = obj(o.place, x=x, y=y, rot=((o.place.rot + now.rot - was.rot) % 360 + 360) % 360)

    # ---- derived state ----
    def index_die(self):
        S = self.S
        S.padBy = {p.num: p for p in (S.die.pads if S.die else [])}

    def index_lands(self):
        S = self.S
        S.landBy = {l.id: l for l in S.lands}

    def prune_wires(self):
        S = self.S
        S.wires = [w for w in S.wires if M.wire_ends(S, w)]

    def refresh_lands(self):
        S = self.S
        if not S.substrate:
            S.lands = []; S.paddle = None; S.drawn = []; S.marks = []; self.index_lands(); return
        b = S.substrate.board
        if S.substrate.selected >= 0: fps = [b.fps[S.substrate.selected]]
        else:
            fps = [f for i, f in enumerate(b.fps)
                   if not any(d.dieMode == "footprint" and d.die and d.die.boardIndex == i for d in S.dies)]
        r = K.lands_from(fps, obj(maxLen=S.maxLand))
        S.lands = [l for l in r.lands if l.id not in S.landSkip]
        S.paddle = r.paddle
        S.landsSkipped = r.skipped
        S.substrate.selectedRef = b.fps[S.substrate.selected].ref if S.substrate.selected >= 0 else ""
        S.drawn = K.drawn_lines(fps)
        # copper marks near the lands, each with the role picked for it or the one its shape suggests
        near = S.lands + ([S.paddle] if S.paddle else [])
        box = ([min(l.x - l.w for l in near) - 2, min(l.y - l.h for l in near) - 2,
                max(l.x + l.w for l in near) + 2, max(l.y + l.h for l in near) + 2] if near else None)
        S.marks = K.marks_from(fps, box)
        self.apply_mark_roles()
        self.index_lands()

    def apply_mark_roles(self):
        "each mark's role, then the datum letters B and C: as picked, or the two align marks farthest apart"
        S = self.S
        for m in S.marks:
            m.role = S.fidRole.get(m.id) or m.auto
            m.datum = None
        live = [m for m in S.marks if m.role != "off"]
        pick = S.fidDatum
        if not pick:
            al = [m for m in live if m.role == "align"]
            far, pick = -1, {}
            for i in range(len(al)):
                for j in range(i + 1, len(al)):
                    d = hypot(al[i].cx - al[j].cx, al[i].cy - al[j].cy)
                    if d > far: far, pick = d, {"B": al[i].id, "C": al[j].id}
        for k, id_ in pick.items():
            m = next((x for x in live if x.id == id_), None)
            if m: m.datum = k

    # ---- pairing ----
    def compute_regimes(self):
        S = self.S
        self.regimes = {}
        if not S.die or not S.lands: return
        for k, R in M.REGIMES.items():
            if R.get("needs") and not R["needs"](S):
                self.regimes[k] = None
                continue
            wires = R["run"](S)
            self.regimes[k] = obj(wires=wires, m=M.measure(S, wires))

    def apply_regime(self, key: str):
        S = self.S
        if not S.die or not S.lands:
            S.wires = [w for w in S.wires if w.pinned or not M.wire_touches_die(S, w, S.active)]
            self.prune_wires()
            return
        R = M.REGIMES.get(key)
        if key != "manual" and (not R or (R.get("needs") and not R["needs"](S))): return
        # a regime replaces its own wires only: the board speaks for every die, the others for the selected one
        all_ = key == "board"
        if all_:
            for d in S.dies: d.regime = key
        else: S.regime = key
        kept = [w for w in S.wires if w.pinned or (not all_ and M.wire_die_id(S, w) != S.active)]
        if key == "manual": S.wires = kept
        else:
            # a pad already spoken for keeps its wire, whichever end of that wire it is
            taken = set()
            for w in kept:
                for k in M.wire_end_keys(S, w): taken.add(k)
            S.wires = kept + [w for w in R["run"](S)
                              if not any(not k.startswith("land\t") and k in taken for k in M.wire_end_keys(S, w))]
        self.prune_wires()

    def pick_regime(self) -> str:
        "the regime worth showing first: the board's own wires when it has them, else one that pairs most pads uncrossed"
        S = self.S
        self.compute_regimes()
        rg = self.regimes
        if rg.get("board") and rg["board"].m.wires: return "board"
        ok = lambda k: rg.get(k) and rg[k].m.wires >= 0.8 * len(S.die.pads) and not rg[k].m.cross
        if ok("number"): return "number"
        if ok("nets"): return "nets"
        return "ring"

    def regen_wires(self):
        "a new substrate starts the wires again, for every die"
        S = self.S
        S.wires = []
        dies = self.placed_dies()
        for d in dies:
            if d is not dies[0] and d.regime == "manual": continue
            if S.lands: with_die(S, d, lambda: self.apply_regime(self.pick_regime()))
            if d.regime == "board": break

    def place_dies(self):
        S = self.S
        if S.substrate:
            for d in M.stack_order(S):
                if not d.die.placed:
                    def go(d=d):
                        M.auto_place(S)
                        d.die.placed = True
                    with_die(S, d, go)

    def after_sources(self, scope: str | None = None):
        "scope 'die': only the selected die's source changed, so only its wires go"
        S = self.S
        self.index_die(); self.refresh_lands()
        self.place_dies()
        if scope == "die" and self.many_dies():
            S.wires = [w for w in S.wires if not M.wire_touches_die(S, w, S.active)]
            if S.die and S.lands and S.regime != "manual": self.apply_regime(self.pick_regime())
        else: self.regen_wires()
        self.prune_wires()

    # ---- loading ----
    def set_substrate(self, board, text: str, file_name: str):
        S = self.S
        selected = 0 if board.kind == "footprint" else K.suggest_substrate(board)
        # the app also builds the board's drawing here (view.js buildBoardPaths). Of that, only its bounds are used by
        # anything written: the .wb.svg measures from the board's corner
        S.substrate = obj(board=board, text=text, fileName=file_name, selected=selected, kind=board.kind)
        S.substrate.bounds = board_bounds(board)
        S.boardWires = K.board_wires(board) if board.kind == "board" else []
        from_board = K.board_types(board)
        for t in from_board:
            t.colour = t.colour or (next((o for o in S.types if o.name == t.name), None) or {}).get("colour") or "#e8b84a"
            i = next((k for k, o in enumerate(S.types) if o.name == t.name), -1)
            if i >= 0: S.types[i] = obj(S.types[i], t)
            else: S.types.append(t)
        if from_board: self.note(f"Read {len(from_board)} wire types from the board.")
        S.landSkip = []
        S.fidRole = K.mark_roles(board)
        S.fidDatum = K.mark_datums(board)
        S.existingDie = None
        if board.kind == "board":
            d = next((f for f in board.fps if f.wbKind == "die"), None)
            if d:
                die = K.die_from_footprint(d)
                a, b = K.rot(*M.die_centre(die), d.rot)
                S.existingDie = obj(x=d.x + a, y=d.y + b, rot=d.rot)
        for d in S.dies:
            if d.die: d.die.placed = False

    def load_substrate_text(self, text: str, name: str):
        low = name.lower()
        board = K.parse_footprint_file(text) if low.endswith(".kicad_mod") else K.parse_board(text)
        if board.kind == "footprint":
            ref = board.fps[0].ref
            board.fps[0].ref = ref if ref and not re.search("REF", ref) else "J1"
        self.set_substrate(board, text, name)
        return board

    def use_footprint_die(self, fp, file_name: str, text: str | None = None, board_index: int | None = None):
        S = self.S
        die = K.die_from_footprint(fp)
        die.fileName = file_name
        die.sourceText = text
        if board_index is not None:
            die.boardIndex = board_index
            S.place = obj(S.place, x=fp.x, y=fp.y, rot=fp.rot)
            die.placed = True
        self.art_from_images(die)
        S.die = die; S.dieMode = "footprint"; S.layers = None
        self.gds.lib = None; self.gds.file = None
        S.netOverride = {}; S.dieRemoved = []
        S.existingDie = None
        self.after_sources("die")
        self.note(f"Die from footprint: {len(die.pads)} pads.")

    def art_from_images(self, die):
        "a die footprint's own picture, as the die's artwork"
        ims = die.images
        if not ims: return
        try:
            import base64
            from .raster import Raster
            die.artCanvas = Raster.from_png(base64.b64decode(ims[0].b64))
        except Exception:      # a picture this can't read is left out, as the app leaves out one the browser can't
            return
        del die["images"]

    def build_options(self) -> Obj:
        o = self.S.gdsOpts
        try: rx = re.compile(o.markText, re.I) if o.markText else None
        except re.error: rx = None      # a half-typed pattern finds no mark
        return obj(padLayer=o.padLayer, minUm=o.minUm, maxUm=o.maxUm, peripheralOnly=o.peripheralOnly, corner=o.corner,
                   dir=o.dir, markRe=rx, firstKey=o.firstKey, removed=o.removed, labelLayer=o.labelLayer)

    def rebuild_gds(self):
        S, g = self.S, self.gds
        prev = S.die
        die = G.build_die(g.lib, g.top, obj(self.build_options(), candidates=g.cands))
        die.pop("candidatesRaw", None)
        if prev and prev.artCanvas: die.artCanvas = prev.artCanvas
        die.fileName = (prev and prev.fileName) or (g.file and os.path.basename(g.file))
        die.placed = prev.placed if prev else False
        self.apply_net_overrides(die)
        S.die = die

    def apply_net_overrides(self, die):
        S = self.S
        for p in die.pads:
            if p.key in S.netOverride: p.net = S.netOverride[p.key] or None
        if die.source == "footprint" and S.dieRemoved:
            die.pads = [p for p in die.pads if p.key not in S.dieRemoved]

    def select_cell(self, name: str | None):
        S, g = self.S, self.gds
        top = g.lib.cells.get(name) or g.lib.tops[0]
        g.top = top
        S.gdsOpts.cell = top.name
        g.cands = G.pad_candidates(g.lib, top, self.build_options())
        if not any(c.key == S.gdsOpts.padLayer for c in g.cands):
            S.gdsOpts.padLayer = g.cands[0].key if g.cands else None
        S.layers = G.default_layers(g.lib, top)
        S.die = None
        self.rebuild_gds()
        S.die.placed = False

    def load_gds(self, path: str, data: bytes | None = None):
        S, g = self.S, self.gds
        if re.search(r"\.(oas|oasis)$", path, re.I): raise ValueError("OASIS isn't supported yet. Export the die as GDS first.")
        if data is None:
            with open(path, "rb") as f: data = f.read()
        if ext_of(path) in ("gz", "gds.gz"): data = gzip.decompress(data)
        lib = G.parse(data)
        g.lib = lib; g.file = path
        S.dieMode = "gds"
        S.netOverride = {}; S.dieRemoved = []
        S.gdsOpts.update(firstKey=None, removed=[], padLayer=None, corner="auto")
        self.select_cell(lib.tops[0].name)
        S.die.fileName = os.path.basename(path)
        self.after_sources("die")
        d, i = S.die, S.die.info
        self.note(f"{os.path.basename(path)}: {to_fixed(d.x1 - d.x0, 2)} x {to_fixed(d.y1 - d.y0, 2)} mm, "
                  f"{len(d.pads)} pads on {i.padLayer}, {i.netsFound} named.")

    def render_art(self, px: int | None = None):
        """draw the selected die's artwork from its GDS, as the app does after loading one, at px on its long side
        (default the die's artPx). The app draws at 4096; drawing in Python is slower, so wbsvg build asks for less."""
        S, g = self.S, self.gds
        if not g.lib or not S.die or not S.layers: return
        S.die.artCanvas = G.render(g.lib, g.top, S.layers, px or S.gdsOpts.artPx)

    def set_gds_opt(self, key: str, value):
        "change one of the selected die's GDS options, as its field in the app does"
        S, g = self.S, self.gds
        S.gdsOpts[key] = value
        if not g.lib: raise ValueError("this die has no GDS to read again")
        if key == "cell":
            self.select_cell(value)
            S.die.fileName = os.path.basename(g.file) if g.file else S.die.fileName
            self.after_sources("die")
            return
        if key in ("minUm", "maxUm"): g.cands = G.pad_candidates(g.lib, g.top, self.build_options())
        if key in ("corner", "dir"): S.gdsOpts.firstKey = None
        self.rebuild_gds()
        self.finish_die()

    def finish_die(self):
        S = self.S
        self.index_die(); self.prune_wires()
        if S.regime != "manual": self.apply_regime(S.regime)
        self.compute_regimes()

    def try_die_in_board(self):
        "every die footprint in the board comes in as a die, named by its reference, because its wires call it that"
        S = self.S
        b = S.substrate.board
        found = sorted(((f, i) for i, f in enumerate(b.fps) if f.wbKind == "die"),
                       key=lambda x: (natural_key(x[0].ref or ""), x[1]))
        if not found or self.placed_dies(): return
        S.dies = [d for d in S.dies if d.die or d.id == S.active]
        for n, (f, i) in enumerate(found):
            die = K.die_from_footprint(f)
            die.fileName = S.substrate.fileName; die.boardIndex = i; die.placed = True
            # one die keeps the name D1; several take their references, because their wires tell them apart by it
            ref = (f.ref if len(found) > 1 and f.ref and not re.search("REF", f.ref)
                   and not any(d.id == f.ref and (k > 0 if n == 0 else True) for k, d in enumerate(S.dies)) else None)
            if n == 0:
                d = self.slot()
                if ref: d.id = ref; S.active = ref
            else:
                d = new_slot(ref or self.next_die_id(), "board")
                S.dies.append(d)
            d.place = obj(d.place, x=f.x, y=f.y, rot=f.rot)
            d.die = die; d.dieMode = "footprint"
            d.padBy = {p.num: p for p in die.pads}
            pr = f.props or {}
            if truthy(pr.get("wb_thickness_um")): d.place.thick = to_number(pr["wb_thickness_um"])
            if truthy(pr.get("wb_attach_um")): d.place.attach = to_number(pr["wb_attach_um"])
            if truthy(pr.get("wb_sits_on")):
                d.place.on = pr["wb_sits_on"]
                bu = to_number(pr.get("wb_bottom_um"))
                d.place.customUm = bu if truthy(bu) else 0
            if to_number(pr.get("wb_position_tol_um")) > 0: d.place.tol = to_number(pr["wb_position_tol_um"])
            self.art_from_images(die)
        # a die that names something not in this board keeps the height the board recorded
        for d in S.dies:
            if d.place.on and d.place.on not in ("board", "custom") and not M.die_by_id(S, d.place.on): d.place.on = "custom"
        S.existingDie = None

    def load(self, *paths: str, role: str | None = None):
        """read files as dropping them on the app together does: boards, GDS, footprints, and project files that go
        with the board. role 'die' or 'substrate' says what a lone .kicad_mod is."""
        S = self.S
        mods, rest, side = [], [], []
        for p in paths:
            e = ext_of(p)
            (mods if e == "kicad_mod" else side if e in ("kicad_pro", "kicad_sch") else rest).append(p)
        fresh = {}
        for p in side: fresh["pro" if ext_of(p) == "kicad_pro" else "sch"] = _read_text(p)
        for p in rest:
            e = ext_of(p)
            if e == "kicad_pcb":
                S.sidecars = {}
                self.load_substrate_text(_read_text(p), os.path.basename(p))
                if not S.die or S.dieMode != "gds": self.try_die_in_board()
                self.after_sources()
                self.note(f"{os.path.basename(p)}: {len(S.substrate.board.fps)} footprints.")
            elif e in GDS_EXT: self.load_gds(p)
            elif e in ("oas", "oasis"): raise ValueError("OASIS isn't supported yet. Export the die as GDS first.")
            elif e == "svg": self.open_wb_svg(_read_text(p), os.path.basename(p))
            else: raise ValueError(f"{os.path.basename(p)} isn't a file this reads. It takes .kicad_pcb, .kicad_mod, .gds, .gds.gz and .wb.svg.")
        if side: S.sidecars.update(fresh)
        if not mods: return
        parsed = []
        for p in mods:
            text = _read_text(p)
            parsed.append(obj(path=p, text=text, board=K.parse_footprint_file(text)))

        def area(p):
            d = K.die_from_footprint(p.board.fps[0])
            return (d.x1 - d.x0) * (d.y1 - d.y0)

        def assign(p, as_):
            if as_ == "die": self.use_footprint_die(p.board.fps[0], os.path.basename(p.path), text=p.text)
            else:
                self.load_substrate_text(p.text, os.path.basename(p.path))
                self.after_sources()
                self.note(f"{os.path.basename(p.path)} is the substrate: {len(S.lands)} lands.")

        if role:
            for p in parsed: assign(p, role)
            return
        if len(parsed) >= 2:
            # of two footprints, the die is the one that fits inside the other
            parsed.sort(key=area, reverse=True)
            assign(parsed[0], "substrate")
            assign(parsed[1], "die")
        else:
            p = parsed[0]
            assign(p, "die" if p.board.fps[0].wbKind == "die" or S.substrate else "substrate")

    def open_wb_svg(self, text: str, name: str):
        """open a .wb.svg as the app does: it replaces the session, and is rewritten as a board in the form the app
        writes for KiCad and opened as one, so everything after works as it does for that board"""
        from . import rules as DRC, svgdoc as WB
        if not WB.looks(text): raise ValueError(f"{name} is an SVG but not a wirebond.svg: it has no wb: namespace.")
        doc = WB.parse(text)
        self.S = S = new_session()
        # its wire profiles join the built-in ones, replacing any of the same name
        for p in doc.profiles:
            if p.choice: continue
            i = next((k for k, t in enumerate(S.types) if t.name == p.name), -1)
            was = S.types[i] if i >= 0 else None
            t = obj(name=p.name, family=was.family if was else "custom", style=p.style, material=p.material, d=p.d, dir=p.dir,
                    moves=p.moves, interp=p.interp, colour=(was and was.colour) or p.colour or "#e8b84a")
            if i >= 0: S.types[i] = t
            else: S.types.append(t)
        # rules the file states are on at its numbers; the ones it leaves out were off when it was written
        rule = lambda id_, v: obj(value=S.rules[id_].value if v is None else v, on=v is not None)
        S.rules = DRC.normalise(obj(S.rules, wireGap=rule("wireGap", doc.rules.gap), edgeClear=rule("edgeClear", doc.rules.edge),
                                    globTop=rule("globTop", doc.glob)))
        S.sidecars = {}
        self.load_substrate_text(WB.to_kicad(doc), name)
        self.try_die_in_board()
        for src in doc.dies:
            d = M.die_by_id(S, src.id) or (self.placed_dies()[0] if len(doc.dies) == 1 else None)
            if not d or not d.die: continue
            if src.cell: d.die.info = obj(d.die.info, cell=src.cell, padLayer=src.padLayer)
            if src.art:
                d.die.images = [obj(b64=src.art)]
                self.art_from_images(d.die)
        self.after_sources()
        # the file's own bond points, where they differ from where the app would put them: kept as offsets on the wire
        by_seq = {w.seq: w for w in doc.wires}
        for w in S.wires:
            f = by_seq.get(w.seq)
            e = f and M.wire_ends(S, w)
            if not e: continue
            a, b, far = [f.x1 / 1000, f.y1 / 1000], [f.x2 / 1000, f.y2 / 1000], 5e-4
            if hypot(a[0] - e.a[0], a[1] - e.a[1]) > far:
                x, y = M.board_to_die(e.die.place, *a)
                w.padOff = [x - e.pad.x, y - e.pad.y]
            if hypot(b[0] - e.b[0], b[1] - e.b[1]) > far:
                if e.land:
                    ax = M.land_axis(e.land)
                    dx, dy = b[0] - e.land.x, b[1] - e.land.y
                    w.landOff = [dx * ax.ux + dy * ax.uy, -dx * ax.uy + dy * ax.ux]
                else:
                    x, y = M.board_to_die(e.toDie.place, *b)
                    w.toPadOff = [x - e.toPad.x, y - e.toPad.y]
        self.note(f"Opened {name}: {len(self.placed_dies())} die, {len(S.lands)} lands, {len(S.wires)} of {len(doc.wires)} wires."
                  + (" " + " ".join(doc.notes) if doc.notes else ""),
                  "err" if doc.seal == "data changed" else "warn" if doc.seal == "drawing changed" else "")

    def add_die(self):
        "a new, empty die slot, selected, for the next die loaded"
        S = self.S
        d = new_slot(self.next_die_id(), "manual")
        S.dies.append(d)
        S.active = d.id
        return d

    # ---- placement, as the Placement fields set it ----
    def set_place(self, **changes):
        S = self.S
        was = obj(S.place)
        S.place.update(changes)
        self.carry_stack(self.slot(), was)

    def rotate_die(self, deg: float):
        "turn the selected die about its centre"
        S = self.S
        cx, cy = M.die_to_board(S.place, *M.die_centre(S.die))
        r = ((deg % 360) + 360) % 360
        ax, ay = K.rot(*M.die_centre(S.die), r)
        self.set_place(rot=r, x=cx - ax, y=cy - ay)

    def move_die_centre(self, x: float, y: float):
        "put the selected die's centre at x, y on the board, in mm"
        S = self.S
        ax, ay = K.rot(*M.die_centre(S.die), S.place.rot)
        self.set_place(x=x - ax, y=y - ay)

    def select_substrate(self, ref: str):
        "use the footprint with this reference as the one holding the lands, as the Substrate field does"
        S = self.S
        i = next((k for k, f in enumerate(S.substrate.board.fps) if f.ref == ref), None)
        if i is None: raise ValueError(f"no footprint {ref} in {S.substrate.fileName}")
        S.substrate.selected = i
        S.landSkip = []
        self.refresh_lands()
        for d in self.placed_dies(): d.die.placed = False
        self.place_dies()
        self.regen_wires()

    # ---- checks ----
    def checks(self):
        return M.check(self.S)

    # ---- the export menu ----
    def die_file_names(self) -> dict:
        "a file name for each die: its own name, unless two die share one"
        from .export import safe
        dies = self.placed_dies()
        count = lambda n: sum(1 for d in dies if safe(d.die.name) == n)
        out = {}
        for d in dies:
            n = safe(d.die.name)
            out[d.id] = f"{n}_{safe(d.id)}" if count(n) > 1 else n
        return out

    def manifest(self, d) -> str:
        "a die's die.json: what it is and where its pads are"
        from .brand import BRAND
        S, die, P = self.S, d.die, d.place
        stack = {}
        if self.many_dies():
            stack = {"id": d.id, "sits_on": P.on if M.die_support(S, d) else "custom" if P.on == "custom" else "board",
                     "bottom_um": M.die_bottom(S, d)}
        info = die.info or {}
        m = {"made_with": BRAND.credit, "name": die.name, "source": die.source, "file": die.fileName,
             "w_mm": die.x1 - die.x0, "h_mm": die.y1 - die.y0, "thickness_um_assumed": P.thick, "attach_um_assumed": P.attach}
        m.update(stack)
        m["pad_layer"] = info.get("padLayer") or None
        m["pin1"] = ({"corner": info.get("corner"), "source": info.get("cornerSource"), "direction": info.get("dir")}
                     if info.get("cornerSource") else None)
        m["pads"] = [{"num": p.num, "net": p.net, "side": p.side, "x_mm": _js_fixed_num(p.x, 6), "y_mm": _js_fixed_num(p.y, 6),
                      "w_um": _js_fixed_num(p.w * 1000, 3), "h_um": _js_fixed_num(p.h * 1000, 3)} for p in die.pads]
        return _json_like_js(m)

    def zip_readme(self, what: str) -> str:
        from .brand import BRAND
        return "\r\n".join([what, "", BRAND.credit, f"{BRAND.app} lays out wire bonds for KiCad, in the browser: {BRAND.site}",
                            f"The {BRAND.name} format, the Python tools and the source: {BRAND.url}",
                            f"(c) {BRAND.author}, {BRAND.license} licence.", ""])

    def base_name(self) -> str:
        "what the app names the board's files after: the substrate's file name, else the die's"
        from .export import safe
        S, dies = self.S, self.placed_dies()
        if S.substrate: return safe(re.sub(r"(\.wb)?\.[^.]+$", "", S.substrate.fileName, flags=re.I))
        return "wbsvg_die" if len(dies) > 1 else safe(dies[0].die.name)

    def files(self, *what: str) -> dict:
        """the files the export menu writes, by name: 'board' (the bonded board, its STEP, and the project files that
        came with it), 'step', 'wbsvg', 'bondlist', 'kit' (each die's footprint with its 3D model, symbol, STEP and
        die.json, in a folder), 'footprint', 'symbol'. The app zips several files; these are returned as they are,
        with folder names in the keys."""
        from . import export as X
        S = self.S
        dies = self.placed_dies()
        if not dies: raise ValueError("there's no die to write")
        names = self.die_file_names()
        out: dict = {}
        want = set(what)
        kit_dir = ("wbsvg_die" if len(dies) > 1 else names[dies[0].id]) + "_kit"
        if "kit" in want:
            lib = "wbsvg_die.pretty"
            for d in dies:
                name = names[d.id]
                step = X.die_step(d.die, d.place.thick, d.place.attach, name, d.art3d)
                out[f"{kit_dir}/{lib}/{name}.kicad_mod"] = X.die_footprint_file(d.die, obj(step=step, name=name if len(dies) > 1 else None))
                out[f"{kit_dir}/{name}.kicad_sym"] = X.symbol_file(d.die)
                out[f"{kit_dir}/{name}.step"] = step
                out[f"{kit_dir}/{name}.die.json"] = self.manifest(d)
            out[f"{kit_dir}/README.txt"] = self.zip_readme(
                "A die kit for KiCad: each die's footprint in wbsvg_die.pretty with its 3D model embedded, its schematic "
                "symbol, the same 3D model as a loose STEP, and a JSON manifest of its pads.")
        if "footprint" in want:
            for d in dies: out[f"{names[d.id]}.kicad_mod"] = X.die_footprint_file(d.die, obj(name=names[d.id]))
        if "symbol" in want:
            for d in dies: out[f"{names[d.id]}.kicad_sym"] = X.symbol_file(d.die)
        if want & {"board", "step"}:
            if not S.substrate: raise ValueError("a board needs a substrate to sit on: give a .kicad_pcb or .kicad_mod")
            r = X.assemble(S)
            base = self.base_name() + "_bonded"
            for k, v in r.files.items():
                if k == "assembly.kicad_pcb":
                    if "board" in want: out[base + ".kicad_pcb"] = v
                elif k == "bond.step":
                    if "step" in want: out[re.sub(r"_bonded$", "_bond", base) + ".step"] = v
                elif "board" in want: out[k] = v
            if "board" in want:
                if S.sidecars.get("pro"): out[base + ".kicad_pro"] = S.sidecars["pro"]
                if S.sidecars.get("sch"): out[base + ".kicad_sch"] = S.sidecars["sch"]
                if S.substrate.kind == "board" and not S.sidecars.get("pro"):
                    self.note("No .kicad_pro was given, so KiCad will apply its default design rules to the bonded board.", "warn")
            for n in r.notes: self.note(n, "warn")
        if "bondlist" in want:
            out[("wbsvg_die" if len(dies) > 1 else X.safe(dies[0].die.name)) + ".bondlist.csv"] = X.bondlist(S)
        if "wbsvg" in want:
            out[self.base_name() + ".wb.svg"] = X.wb_svg(S)
        return out


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8", newline="") as f:
        return f.read()


def _json_like_js(v) -> str:
    "JSON.stringify(v, null, 1): one-space indent, numbers as JavaScript writes them"
    from ._js import num

    def enc(x, ind):
        pad, pad1 = "\n" + " " * ind, "\n" + " " * (ind + 1)
        if x is None: return "null"
        if x is True: return "true"
        if x is False: return "false"
        if isinstance(x, (int, float)):
            return num(x) if math.isfinite(x) else "null"
        if isinstance(x, str): return json.dumps(x, ensure_ascii=False)
        if isinstance(x, dict):
            items = [(k, y) for k, y in x.items()]
            if not items: return "{}"
            return "{" + ",".join(pad1 + json.dumps(str(k), ensure_ascii=False) + ": " + enc(y, ind + 1) for k, y in items) + pad + "}"
        if isinstance(x, (list, tuple)):
            if not x: return "[]"
            return "[" + ",".join(pad1 + enc(y, ind + 1) for y in x) + pad + "]"
        raise TypeError(type(x))

    return enc(v, 0)
