"""wbsvg, the library: it reads every example, agrees with drc.py, which reads through it, and
handles several die, a turned die and die-to-die wires."""
import csv, io, json, math, os, re, sys
import pytest
import wbsvg
from wbsvg import drc
DATA = os.path.join(os.path.dirname(__file__), "data")
EX = os.path.join(DATA, "example.wb.svg")
TWO = os.path.join(DATA, "two_die.wb.svg")
STACK = os.path.join(DATA, "stacked_die.wb.svg")
ALL = [EX, os.path.join(DATA, "profiles.wb.svg"), TWO, STACK]


@pytest.mark.parametrize("path", ALL, ids=os.path.basename)
def test_every_example_reads_and_passes(path):
    a = wbsvg.load(path)
    assert a.wires and a.pads and a.lands and a.profiles
    assert a.check().errors == []


@pytest.mark.parametrize("path", ALL, ids=os.path.basename)
def test_every_bond_lies_on_what_it_names(path):
    a = wbsvg.load(path)
    for w in a.wires:
        assert a.source(w).contains(w.x1, w.y1), w.name
        assert a.target(w).contains(w.x2, w.y2), w.name


def test_it_reads_what_drc_reads():
    a, m = wbsvg.load(EX), drc.rd(EX)
    assert [w.name for w in a.wires] == [w["name"] for w in sorted(m["wires"], key=lambda w: w["seq"])]
    assert {p.name: (p.net, p.x, p.y) for p in a.pads} == {p["name"]: (p["net"], p["x"], p["y"]) for p in m["pads"]}
    assert {l.name: (l.net, l.x, l.y) for l in a.lands} == {l["name"]: (l["net"], l["x"], l["y"]) for l in m["lands"]}
    d = a.die()
    assert (d.x, d.y, d.w, d.h, d.rotation) == (m["die"]["tx"], m["die"]["ty"], m["die"]["w"], m["die"]["h"], 0)
    assert a.rules == {"wire_gap": 60, "edge_clear": 40, "fid_clear": 150}
    assert [(f.name, f.frame, round(f.x, 6), round(f.y, 6)) for f in a.fiducials] == \
           [(f["name"], f["frame"], *(round(v, 6) for v in drc.fref(f, m))) for f in m["fid"]]


def test_the_bondlist_is_what_drc_export_writes(tmp_path):
    rows = wbsvg.load(EX).bondlist()
    drc.export(drc.rd(EX), str(tmp_path / "x"))
    want = list(csv.DictReader(open(tmp_path / "x.bondlist.csv", newline="")))
    assert len(rows) == len(want)
    for r, w in zip(rows, want):
        for k, v in w.items():
            assert str(wbsvg._n(r[k])) == v, (r["wire"], k)


def test_wire_lengths_and_heights_follow_the_profile():
    a, m = wbsvg.load(EX), drc.rd(EX)
    S = {s["role"]: s for s in m["stack"]}
    ztop = S["die"]["z"] + S["die"]["t"]
    pf = {p["name"]: p for p in m["prof"]}
    for w in m["wires"]:
        pts = drc.loop(pf[w["profile"]]["moves"], math.dist((w["x1"], w["y1"]), (w["x2"], w["y2"])), -ztop)
        x = a.wire(w["name"])
        assert x.length == pytest.approx(drc.plen(pts)) and x.loop_top == pytest.approx(ztop + max(z for _, z in pts))
    w = a.wire("W01")
    P = w.loop3d()
    assert P[0] == (w.x1, w.y1, 305) and P[-1] == pytest.approx((w.x2, w.y2, 0))


def test_check_runs_drc_design_rules_on_every_file():
    r = wbsvg.load(EX).check()
    assert r.full and r.ok and r.metrics["place"]["tol"] == 50
    for path in (TWO, STACK):   # several die, a turned die, stacked die and die-to-die wires
        r = wbsvg.load(path).check()
        assert r.full and r.ok and r.metrics["wires"] == 86 and set(r.metrics["fid"]) == {"board", "D1", "D2"}
        assert not any("design rules not run" in n for n in r.notes) and any("die-to-die wire(s) join nets" in n for n in r.notes)


def test_check_finds_a_bond_off_its_pad_on_any_file():
    text = open(TWO, encoding="utf-8").read().replace('x1="7560" y1="10503"', 'x1="7660" y1="10503"', 1)
    r = wbsvg.loads(text).check()
    assert [e for e in r.errors if not e.startswith("seal:")] == ["W01: first bond off pad D1.1"]   # the edit breaks the seal too
    text = open(EX, encoding="utf-8").read().replace('wb:to="L1"', 'wb:to="L999"', 1)
    assert "W01: wb:to 'L999' is not a land" in wbsvg.loads(text).check().errors


def test_two_die():
    a = wbsvg.load(TWO)
    assert [d.name for d in a.dies] == ["D1", "D2"] and len(a.pads) == 99
    d2d = a.query("wire", to_kind="die")
    assert len(d2d) == 12 and all(w.from_die == "D1" and w.to.startswith("D2.") for w in d2d)
    assert {(w.z1, w.z2) for w in d2d} == {(305, 225)}   # D1's top to D2's
    assert a.board.w == 22000 and {f.name for f in a.fiducials if f.in_board_view} == {"FID1", "FID2"}
    assert [p.name for p in a.parts] == ["C1", "C2", "C3", "C4"] and a.parts[0].value == "100n"


def test_a_turned_stacked_die():
    a = wbsvg.load(STACK)
    d1, d2 = a.die("D1"), a.die("D2")
    assert d2.rotation == 180 and (d2.z_bottom, d2.z_top) == (330, 530)
    assert d2.from_board(*d2.to_board(12, 34)) == pytest.approx((12, 34))
    # turned half a turn, its origin is the top-right corner on the board
    assert d2.corners()[0] == pytest.approx((d2.cx + d2.w / 2, d2.cy - d2.h / 2))
    down = [w for w in a.wires if w.from_die == "D2" and w.to_kind == "die"]
    assert down and all(w.z1 == 530 and w.z2 == 305 for w in down)


def test_queries():
    a = wbsvg.load(EX)
    vss = a.net("VSS")
    assert len(vss.pads) == len(vss.lands) == len(vss.wires) == 10
    assert a.query("wire", net="VSS") == [a.wire(n) for n in vss.wires]
    assert len(a.query("wire", profile=["PWR20"])) == 18
    assert a.query("pad", net=re.compile(r"input_PAD\[\d\]"))[0].ref == "U1.55"
    assert a.query("wire", length=lambda v: v > 3000) == [w for w in a.wires if w.length > 3000]
    assert a.query("land", finish="ENIG") == a.lands
    assert a.query("tolerance")[0].datums == ["A", "B", "C"]
    assert [i.kind for i in a.query("stack")] == ["stack"]
    assert a.wires_on("U1.1") == a.wires_on("L1") == [a.wire("W01")]
    assert a.unbonded_pads() == [] and a.unused_lands() == []
    assert a.profile("STD20").steps(1000) == [(180, 0), (30, 120), (-20, 350)]


@pytest.mark.parametrize("name", wbsvg.Assembly.TABLES)
def test_tables_are_flat_rows(name):
    for path in ALL:
        rows = wbsvg.load(path).table(name)
        assert all(isinstance(v, (str, int, float, bool, type(None))) for r in rows for v in r.values()), (path, name)


def test_bondlist_frames():
    a = wbsvg.load(EX)
    w, b = a.wires[0], a.board
    r = a.bondlist(origin="board", units="mm")[0]
    assert (r["x1_mm"], r["y1_mm"]) == (round((w.x1 - b.x) / 1000, 6), round((b.y + b.h - w.y1) / 1000, 6))
    r = a.bondlist(origin=(w.x1, w.y1))[0]
    assert (r["x1_um"], r["y1_um"]) == (0, 0)


def test_json_is_everything_and_plain():
    d = json.loads(wbsvg.load(STACK).to_json())
    assert d["wires"][0]["from"] == "D1.1" and d["dies"][1]["pads"][0]["ref"].startswith("D2.")
    assert "_m" not in d["dies"][0] and "_loop" not in d["wires"][0]


def test_not_a_wirebond_file():
    with pytest.raises(wbsvg.WirebondError):
        wbsvg.loads('<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>')
    with pytest.raises(wbsvg.WirebondError):
        wbsvg.loads("not xml")


def test_cli(capsys, tmp_path):
    assert wbsvg.main(["info", TWO]) == 0
    assert "D2 (psram_die)" in capsys.readouterr().out
    out = tmp_path / "b.csv"
    assert wbsvg.main(["bondlist", EX, "-o", str(out)]) == 0
    assert out.read_text().splitlines()[0].startswith("seq,tier,wire,net,from,to,x1_um")
    assert wbsvg.main(["query", EX, "wire", "net=VSS|VDD"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 18
    assert wbsvg.main(["check", STACK]) == 0
    assert wbsvg.main(["info", str(tmp_path / "missing.wb.svg")]) == 2


def test_cli_place_and_export(capsys, tmp_path):
    # check, place and export are all wbsvg's: there is no separate drc command.
    assert wbsvg.main(["place", EX, "--dirs", "8"]) == 0
    assert json.loads(capsys.readouterr().out) == pytest.approx(drc.place_limit(drc.rd(EX), 8))
    base = str(tmp_path / "ex")
    assert wbsvg.main(["export", EX, base]) == 0
    assert all(os.path.exists(base + e) for e in (".bondlist.csv", ".fiducials.csv", ".dxf"))
    assert wbsvg.main(["place", str(tmp_path / "missing.wb.svg")]) == 2


def test_seal_command_lists_the_digests(capsys, tmp_path):
    # wbsvg seal: the file's two SHA-256 digests, and exit 0 only when it wasn't changed after it was written.
    text = open(EX, encoding="utf-8").read()
    d, g = re.search(r'wb:data-sha256="(\w+)"', text)[1], re.search(r'wb:drawing-sha256="(\w+)"', text)[1]
    assert wbsvg.main(["seal", EX]) == 0
    out = capsys.readouterr().out
    assert out.startswith("seal: intact") and d in out and g in out and "written as" not in out
    assert wbsvg.load(EX).seal_report() == dict(seal="intact", data=dict(written=d, now=d), drawing=dict(written=g, now=g))
    assert wbsvg.main(["info", EX]) == 0 and d in capsys.readouterr().out
    edited = tmp_path / "edited.wb.svg"
    edited.write_text(text.replace('wb:name="W01"', 'wb:name="W99"'), encoding="utf-8")
    assert wbsvg.main(["seal", str(edited), "--json"]) == 1
    s = json.loads(capsys.readouterr().out)
    assert s["seal"] == "data changed" and s["data"]["written"] == d != s["data"]["now"]
    bare = tmp_path / "bare.wb.svg"
    bare.write_text(re.sub(r'\s+wb:(?:data|drawing)-sha256="[^"]*"', "", text), encoding="utf-8")
    assert wbsvg.main(["seal", str(bare)]) == 1
    out = capsys.readouterr().out
    assert out.startswith("seal: none") and d in out and "(not sealed)" in out
