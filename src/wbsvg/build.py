"""wbsvg build and wbsvg kit: a die and a board in, every file the Wire Bond Bench would export out, with no
questions asked.

    wbsvg build die.gds pads.kicad_mod -o out/
    wbsvg build die.gds board.kicad_pcb board.kicad_pro -o out/
    wbsvg build die.gds board.kicad_pcb --only wbsvg,bondlist
    wbsvg build die.gds ram.gds board.kicad_pcb -o out/          # two die: the second goes beside the first
    wbsvg build die_rev_b.gds board_bonded.kicad_pcb -o out/     # a board bonded before, with a new die
    wbsvg kit die.gds -o kit/                                    # the die kit alone: footprint, symbol, STEP, die.json

    from wbsvg.build import build
    report = build(["die.gds", "board.kicad_pcb"], "out", only=["board", "wbsvg"])

Each question the app asks has an automatic answer, the one the app gives, and a flag to give another (docs/cli.md,
"No questions asked"). report.json says which answers were found, which were assumed and which came from a flag.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import json
import os
import sys

from ._js import obj, wrap
from .bench import GDS_EXT, Bench, ext_of

OUTPUTS = {
    "board": "The bonded .kicad_pcb, with the die, its wires and the wire types, and the 3D model embedded",
    "step": "The 3D model of the die and wires, as .step",
    "wbsvg": "The .wb.svg bond diagram",
    "bondlist": "The bond list, as .csv",
    "kit": "The die kit folder: footprint with its 3D model, symbol, STEP, die.json",
    "footprint": "The die's .kicad_mod alone",
    "symbol": "The die's .kicad_sym alone",
    "fiducials": "The fiducials, as .csv",
    "dxf": "The 3D wires, as .dxf (needs ezdxf)",
    "report": "What it found and what it assumed, as .json",
}
REGIME_NAMES = {"wires": "board", "board": "board", "number": "number", "nets": "nets", "ring": "ring", "drawn": "drawn"}
CORNERS = {"ll": "BL", "lr": "BR", "ul": "TL", "ur": "TR", "bl": "BL", "br": "BR", "tl": "TL", "tr": "TR",
           "labels": "labels", "auto": "auto"}     # labels: pin 1 is the pad labelled 1, numbered by their labels


# The app draws a die's artwork 4096 pixels across. Drawing in Python is slower, and the footprint image is shrunk
# to 1024 anyway, so wbsvg draws at that unless asked.
ART_PX = 1024


class BuildError(Exception):
    pass


def _sort_inputs(paths):
    "the substrate first, then its project files, then each die in the order given"
    board, side, dies, mods = [], [], [], []
    for p in paths:
        if not os.path.exists(p): raise BuildError(f"{p}: no such file")
        e = ext_of(p)
        if e in ("kicad_pcb", "svg"): board.append(p)       # a .wb.svg opens as the board it was written from
        elif e in ("kicad_pro", "kicad_sch"): side.append(p)
        elif e in GDS_EXT: dies.append(p)
        elif e == "kicad_mod": mods.append(p)
        elif e in ("oas", "oasis"): raise BuildError(f"{p}: OASIS isn't supported yet. Export the die as GDS first.")
        else: raise BuildError(f"{p}: not a file wbsvg build reads. It takes .gds, .gds.gz, .kicad_pcb, .kicad_mod, .kicad_pro, .kicad_sch and .wb.svg.")
    if len(board) > 1: raise BuildError("give one board or .wb.svg: " + ", ".join(board))
    return board, side, dies, mods


def _types_from(path):
    with open(path, encoding="utf-8") as f: data = json.load(f)
    if isinstance(data, dict): data = data.get("types", [])
    if not isinstance(data, list) or not all(isinstance(t, dict) and t.get("name") for t in data):
        raise BuildError(f"{path}: wire types are a JSON list of objects with a name, as the app's wire types are")
    return wrap(data)


def build(inputs, out=None, only=None, substrate=None, cell=None, pad_layer=None, corner=None, direction=None,
          regime=None, at=None, rot=None, thick=None, attach=None, types=None, rules=None, art=True, art_px=ART_PX, log=None):
    """Load the inputs as the app would, apply any answers given, check, and write the files asked for to out.
    Returns the report: what was found, assumed and given, the checks, and the files written."""
    only = list(only) if only else [k for k in OUTPUTS]
    bad = [k for k in only if k not in OUTPUTS]
    if bad: raise BuildError(f"--only takes {', '.join(OUTPUTS)}; not {', '.join(bad)}")
    board, side, dies, mods = _sort_inputs(inputs)
    if not dies and not mods and not board: raise BuildError("give a die (.gds or .kicad_mod) and a board or footprint to bond it to")
    b = Bench()
    S = b.S
    given, found, assumed = {}, {}, {}

    # ---- the substrate, and any die the board already holds ----
    if board: b.load(*board, *side)
    elif side: b.load(*side)
    if mods:
        if not board and dies: b.load(*mods[:1], role="substrate"); mods = mods[1:]
        if mods:
            if board or dies: b.load(*mods, role="die")
            else: b.load(*mods)        # two footprints: the die is the one that fits inside the other
    if types:
        for t in _types_from(types):
            t = obj({"family": "custom", "interp": "spline"}, t)
            i = next((k for k, o in enumerate(S.types) if o.name == t.name), -1)
            if i >= 0: S.types[i] = t
            else: S.types.append(t)
        given["types"] = types
    if rules:
        from . import rules as R
        with open(rules, encoding="utf-8") as f: R.import_json(S, f.read())
        given["rules"] = rules
    if substrate:
        if not S.substrate: raise BuildError("--substrate needs a board")
        b.select_substrate(substrate)
        given["substrate"] = substrate

    # ---- each GDS die: the first replaces the die the board holds, if any; the rest go beside it ----
    for k, p in enumerate(dies):
        if k > 0 or (b.placed_dies() and S.die and S.dieMode == "gds"): b.add_die()
        b.load(p)
        if cell: b.set_gds_opt("cell", cell)
        if pad_layer: b.set_gds_opt("padLayer", pad_layer)
        if corner:
            if corner.lower() not in CORNERS: raise BuildError(f"--corner takes ll, lr, ul, ur, labels or auto; not {corner}")
            b.set_gds_opt("corner", CORNERS[corner.lower()])
        if direction: b.set_gds_opt("dir", direction)
        if art: b.render_art(art_px)
    if not b.placed_dies(): raise BuildError("there's no die: give a .gds, or a die's .kicad_mod")
    first = b.placed_dies()[0]
    S.active = first.id
    if cell: given["cell"] = cell
    if pad_layer: given["pad_layer"] = pad_layer
    if corner: given["corner"] = corner
    if direction: given["dir"] = direction

    # ---- placement and pairing ----
    for d in b.placed_dies():
        if thick is not None: d.place.thick = max(0.0, float(thick))
        if attach is not None: d.place.attach = max(0.0, float(attach))
    if thick is not None: given["thick_um"] = thick
    if attach is not None: given["attach_um"] = attach
    if rot is not None:
        b.rotate_die(float(rot)); given["rot"] = rot
    if at is not None:
        b.move_die_centre(*at); given["at_mm"] = list(at)
    if regime:
        key = REGIME_NAMES.get(regime)
        if not key: raise BuildError(f"--regime takes {', '.join(REGIME_NAMES)}; not {regime}")
        for d in b.placed_dies():
            from .session import with_die
            with_die(S, d, lambda: b.apply_regime(key))
            if key == "board": break
        given["regime"] = regime
    if not S.wires: b.note("No wires were made: nothing on the board pairs with the die.", "warn")
    b.compute_regimes()

    # ---- what was found and assumed, die by die ----
    if S.substrate:
        sub = S.substrate
        (given if substrate else found)["substrate"] = sub.selectedRef or "every footprint"
    dies_rep = []
    for d in b.placed_dies():
        die, P, info = d.die, d.place, d.die.info or {}
        props = {}
        if S.substrate and die.boardIndex is not None:
            props = S.substrate.board.fps[die.boardIndex].props or {}
        rep = {"id": d.id, "name": die.name, "source": die.source, "file": die.fileName, "pads": len(die.pads),
               "w_mm": die.x1 - die.x0, "h_mm": die.y1 - die.y0,
               "regime": d.regime, "regime_from": "flag" if regime else "picked",
               "place": {"x_mm": P.x, "y_mm": P.y, "rot": P.rot, "from": "flag" if (at or rot is not None) and d is first
                         else (d.placeNote or {}).get("from") or ("the board" if die.boardIndex is not None else "assumed")},
               "thick_um": P.thick, "thick_from": "flag" if thick is not None else "board" if props.get("wb_thickness_um") else "assumed",
               "attach_um": P.attach, "attach_from": "flag" if attach is not None else "board" if props.get("wb_attach_um") else "assumed"}
        if die.source == "gds":
            rep.update(cell=info.get("cell"), pad_layer=info.get("padLayer"), corner=info.get("corner"),
                       corner_from=info.get("cornerSource"), dir=info.get("dir"), nets_found=info.get("netsFound"),
                       gds_notes=info.get("notes") or [])
        dies_rep.append(rep)

    res = b.checks()
    checks = [{"id": c.id, "label": c.label, "status": c.status, "value": c.value, "wires": len(c.wires or [])} for c in res.list]
    fails = [c for c in checks if c["status"] == "fail"]
    report = {"made_with": None, "inputs": [os.path.basename(p) for p in inputs], "given": given, "found": found,
              "dies": dies_rep, "wires": len(S.wires), "lands": len(S.lands),
              "regimes": {k: (None if v is None else {"wires": v.m.wires, "cross": v.m.cross}) for k, v in b.regimes.items()},
              "checks": checks, "ok": not fails, "notes": [{"kind": k or "info", "text": t} for k, t in b.notes], "files": []}
    from .brand import BRAND
    report["made_with"] = BRAND.credit

    # ---- the files ----
    if out is not None:
        os.makedirs(out, exist_ok=True)
        files = {}
        need_svg = {"wbsvg", "fiducials", "dxf"} & set(only)
        kinds = [k for k in only if k in ("board", "step", "bondlist", "kit", "footprint", "symbol")]
        if need_svg: kinds.append("wbsvg")
        files.update(b.files(*kinds))
        svg_name = next((k for k in files if k.endswith(".wb.svg")), None)
        if {"fiducials", "dxf"} & set(only):
            files.update(_from_svg(files[svg_name], b.base_name(), set(only)))
        if "wbsvg" not in only and svg_name: files.pop(svg_name)
        for name, data in files.items():
            path = os.path.join(out, *name.split("/"))
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            if isinstance(data, (bytes, bytearray)):
                with open(path, "wb") as f: f.write(data)
            else:
                with open(path, "w", encoding="utf-8", newline="") as f: f.write(data)
            report["files"].append(name)
        report["notes"] = [{"kind": k or "info", "text": t} for k, t in b.notes]
        if "report" in only:
            name = b.base_name() + ".report.json"
            report["files"].append(name)
            with open(os.path.join(out, name), "w", encoding="utf-8", newline="\n") as f:
                json.dump(report, f, indent=1, ensure_ascii=False); f.write("\n")
    if log:
        for k, t in b.notes: log(("warning: " if k == "warn" else "error: " if k == "err" else "") + t)
    return report


def _from_svg(svg_text, base, want):
    "the fiducials and the 3D wires, written from the .wb.svg by wbsvg's own reader and exporter"
    import csv, io, tempfile
    from . import drc, loads
    m = drc.model(loads(svg_text))
    out = {}
    if "fiducials" in want and m.get("fid"):
        # as drc.export writes them: in the bond list's die-centred, y-up frame
        cx, cy = drc.dcentre(m["die"])
        f = io.StringIO(newline="")
        c = csv.writer(f)
        c.writerow("frame name role datum x_um y_um".split())
        for fd in m["fid"]:
            x, y = drc.fref(fd, m)
            c.writerow([fd.get("frame", "board"), fd["name"], fd.get("role", "align"), fd.get("datum", ""), drc.n(x - cx), drc.n(cy - y)])
        out[base + ".fiducials.csv"] = f.getvalue()
    if "dxf" in want:
        try:
            import ezdxf  # noqa: F401
        except ImportError:
            raise BuildError("the dxf needs ezdxf: pip install ezdxf, or leave dxf out of --only")
        with tempfile.TemporaryDirectory() as tmp:
            stem = os.path.join(tmp, base)
            drc.export(m, stem)
            with open(stem + ".dxf", "rb") as f: out[base + ".dxf"] = f.read()
    return out


def kit(inputs, out, cell=None, pad_layer=None, corner=None, direction=None, thick=None, attach=None, art=True,
        art_px=ART_PX, log=None):
    "the die kit alone, with no board: footprint with its 3D model, symbol, STEP and die.json for each die"
    return build(inputs, out, only=["kit"], cell=cell, pad_layer=pad_layer, corner=corner, direction=direction,
                 thick=thick, attach=attach, art=art, art_px=art_px, log=log)


# ---- the command line ----
def _xy(s):
    try:
        x, y = (float(v) for v in s.split(","))
        return x, y
    except ValueError:
        raise SystemExit(f"--at takes X,Y in mm, such as 12.5,8; not {s}")


def add_commands(sub):
    "add build and kit to wbsvg's subcommands"
    def common(p):
        p.add_argument("-o", "--out", default=".", help="folder to write into (default: here)")
        p.add_argument("--cell", help="the GDS cell that is the die (default: the top cell)")
        p.add_argument("--pad-layer", help="the GDS layer with the pad openings, such as 37/0 (default: found)")
        p.add_argument("--corner", help="where pin 1 is: ll, lr, ul, ur, or labels to number pads by their labels (default: found, as the app finds it)")
        p.add_argument("--dir", dest="direction", choices=["ccw", "cw"], help="which way the pads are numbered (default ccw)")
        p.add_argument("--thick", type=float, help="die thickness, um (default: the board's, else 280)")
        p.add_argument("--attach", type=float, help="die attach thickness, um (default: the board's, else 25)")
        p.add_argument("--art-px", type=int, default=ART_PX, help=f"draw the die's artwork this many pixels across (default {ART_PX})")
        p.add_argument("--no-art", action="store_true", help="leave the die's artwork out: quicker, and a plain die in 3D")
        p.add_argument("-q", "--quiet", action="store_true", help="print nothing but errors")
    p = sub.add_parser("build", help="bond a die to a board: GDS and KiCad in, every file out",
                       description="Bond a die to a board, as the Wire Bond Bench would, and write the files.")
    p.add_argument("inputs", nargs="+", help=".gds/.gds.gz die (several for several die), .kicad_pcb or .kicad_mod "
                   "substrate, the board's .kicad_pro/.kicad_sch to carry over, or a .wb.svg to start from")
    common(p)
    p.add_argument("--only", help="comma-separated: " + ",".join(OUTPUTS) + " (default: all)")
    p.add_argument("--substrate", help="the footprint holding the lands, by reference, such as J1 (default: suggested)")
    p.add_argument("--regime", help="how pads pair with lands: wires (the board's own), number, nets, ring or drawn (default: picked)")
    p.add_argument("--at", type=_xy, help="the die's centre on the board, X,Y in mm (default: the board's die, else centred on the lands)")
    p.add_argument("--rot", type=float, help="the die's turn, degrees (default: the one with the shortest wires)")
    p.add_argument("--types", help="wire types to add or replace, a JSON list as the app writes them")
    p.add_argument("--rules", help="design rules, a JSON file as the app's Rules tab exports")
    p.set_defaults(run=_run_build)
    k = sub.add_parser("kit", help="the die kit alone, with no board: footprint, symbol, STEP, die.json",
                       description="Write the die kit: the die's footprint with its 3D model, symbol, STEP and die.json.")
    k.add_argument("inputs", nargs="+", help=".gds/.gds.gz or a die's .kicad_mod")
    common(k)
    k.set_defaults(run=_run_kit)


def _say(args):
    return None if args.quiet else (lambda s: print(s, file=sys.stderr))


def _summary(rep, args):
    if args.quiet: return
    for d in rep["dies"]:
        print(f"{d['id']}: {d['name']}, {d['pads']} pads, {d['w_mm']:.3f} x {d['h_mm']:.3f} mm, at {d['place']['x_mm']:.3f}, "
              f"{d['place']['y_mm']:.3f} turned {d['place']['rot']:g}, pairing by {d['regime']}")
    if rep["wires"] or rep["lands"]: print(f"{rep['wires']} wires to {rep['lands']} lands")
    for c in rep["checks"]:
        if c["status"] in ("fail", "warn"): print(f"  {c['status']}: {c['label']}: {c['value']}")
    for f in rep["files"]: print("wrote", os.path.normpath(os.path.join(args.out, f)))


def _run_build(args):
    only = [s.strip() for s in args.only.split(",") if s.strip()] if args.only else None
    try:
        rep = build(args.inputs, args.out, only=only, substrate=args.substrate, cell=args.cell, pad_layer=args.pad_layer,
                    corner=args.corner, direction=args.direction, regime=args.regime, at=args.at, rot=args.rot,
                    thick=args.thick, attach=args.attach, types=args.types, rules=args.rules, art=not args.no_art,
                    art_px=args.art_px, log=_say(args))
    except BuildError as e:
        print("wbsvg build:", e, file=sys.stderr)
        return 2
    _summary(rep, args)
    return 0 if rep["ok"] else 1


def _run_kit(args):
    try:
        rep = kit(args.inputs, args.out, cell=args.cell, pad_layer=args.pad_layer, corner=args.corner,
                  direction=args.direction, thick=args.thick, attach=args.attach, art=not args.no_art,
                  art_px=args.art_px, log=_say(args))
    except BuildError as e:
        print("wbsvg kit:", e, file=sys.stderr)
        return 2
    _summary(rep, args)
    return 0
