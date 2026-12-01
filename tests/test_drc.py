import os, re, sys, tempfile
import pytest
import wbsvg
from wbsvg import drc
DATA = os.path.join(os.path.dirname(__file__), "data")
EX = os.path.join(DATA, "example.wb.svg")
TWO = os.path.join(DATA, "two_die.wb.svg")
STACK = os.path.join(DATA, "stacked_die.wb.svg")

def test_example_passes():
    _, errs = drc.check(drc.rd(EX))
    assert errs == []

def test_round_trip_is_byte_identical():
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "rt.wb.svg")
        drc.write(drc.canon(drc.rd(EX)), out)
        assert open(out, "rb").read() == open(EX, "rb").read()

def test_placement_tolerance_is_read_from_the_indicator_only():
    m = drc.rd(EX)
    assert {k: m['tol'][k] for k in ('width', 'datums', 'char', 'modifier', 'applies')} == dict(width=50, datums="A B C", char="position", modifier="CZ", applies="U1")
    # What the indicator draws, and the zone circles, are not read: changing the drawn text changes nothing.
    text = open(EX, encoding="utf-8").read()
    assert text.count(">⌀50 CZ<") == 1 and 'wb:place-tol' not in text and 'wb:kind="zone"' not in text
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "t.wb.svg")
        open(p, "w", encoding="utf-8").write(text.replace(">⌀50 CZ<", ">⌀80 CZ<"))
        assert drc.rd(p)['tol']['width'] == 50

def test_placement_tolerance_grammar_is_checked():
    text = open(EX, encoding="utf-8").read()
    bad = {'wb:char="position"': 'wb:char="profile"', 'wb:modifier="CZ"': 'wb:modifier="UF"', 'wb:applies-to="U1"': 'wb:applies-to="U9"', 'wb:datums="A B C"': 'wb:datums="A B D"'}
    with tempfile.TemporaryDirectory() as d:
        for old, new in bad.items():
            p = os.path.join(d, "t.wb.svg")
            open(p, "w", encoding="utf-8").write(text.replace(old, new, 1))
            _, errs = drc.check(drc.rd(p))
            assert any(e.startswith("placement") for e in errs), new

def test_the_zone_edge_turn_is_set_by_the_farthest_bonded_pad():
    import math
    m = drc.canon(drc.rd(EX)); C = drc.corners(m)
    assert len(C) == 10 and all(math.hypot(dx, dy) == pytest.approx(25) for _, dx, dy, th in C[:8])
    d = m['die']; R = max(math.hypot(p['x'] + p['w'] / 2 - d['w'] / 2, p['y'] + p['h'] / 2 - d['h'] / 2) for p in drc.tol_pads(m))
    assert 2 * R * math.sin(C[-2][3] / 2) == pytest.approx(25)   # the farthest pad's centre moves exactly to its circle's edge

def test_loose_placement_tolerance_is_caught():
    # The padring's lands are long, so the die can move about 1.4 mm before two wires come too close. A 3 mm zone lets it.
    m = drc.canon(drc.rd(EX)); m['tol']['width'] = 3000
    _, errs = drc.check(m)
    assert any(e.startswith("placement") and ": gap " in e for e in errs)

def test_moved_die_is_caught():
    text = open(EX).read().replace("translate(4534 9061) scale(1 -1)", "translate(4734 9061) scale(1 -1)")
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "t.wb.svg")
        open(p, "w").write(text)
        _, errs = drc.check(drc.rd(p))
    assert errs

# ---- fiducials (draft) ----
def test_fiducials_read_in_both_frames():
    F = {f['name']: f for f in drc.rd(EX)['fid']}
    assert (F['F1']['frame'], F['F1']['role'], F['F1']['datum']) == ('board', 'align', 'B')
    assert F['P1']['role'] == 'orient'
    assert (F['QR']['frame'], F['QR']['shape'], F['LOGO']['shape']) == ('U1', 'rect', 'rect')
    m = drc.rd(EX)
    assert drc.fref(F['QR'], m) == pytest.approx((4534 + 26 + 71.4, 9061 - 26 - 71.4))   # box centre, out of the die's flipped frame

def test_look_alike_eye_points_warn():
    m = drc.canon(drc.rd(EX)); F = {f['name']: f for f in m['fid']}
    qr = F['QR']; mark = F['LOGO']; d = m['die']   # a second QR code, turned 180 deg about the die centre
    mark.clear(); mark.update(name='QR2', frame='U1', role='align', shape='rect', w=qr['w'], h=qr['h'],
                              x=d['w'] - qr['x'] - qr['w'], y=d['h'] - qr['y'] - qr['h'])
    res, errs = drc.check(m)
    assert errs == [] and any(w.startswith('F5') for w in res.get('warn', []))

def test_fiducial_near_a_land_or_off_the_die_is_an_error():
    m = drc.canon(drc.rd(EX)); F = {f['name']: f for f in m['fid']}
    l = m['lands'][0]; F['P1'].update(x=l['x'] + l['w'] + 100, y=l['y'])
    F['LOGO']['x'] = 3900   # past the die's right edge, at 3932
    _, errs = drc.check(m)
    assert any(e.startswith('F3 P1') for e in errs) and any(e.startswith('F2 U1.LOGO') for e in errs)

def test_one_eye_point_warns():
    m = drc.canon(drc.rd(EX)); m['fid'] = [f for f in m['fid'] if f['name'] != 'LOGO']
    res, errs = drc.check(m)
    assert errs == [] and any(w.startswith('F1 U1') for w in res['warn'])

def test_curved_fiducial_path_is_refused():
    try:
        drc.pathpts('M0,0 C10,10 20,10 30,0 Z')
    except ValueError:
        return
    assert False, 'a curve should be refused'


# ---- several die, turned die, stacked die: drc reads through wbsvg's reader ----
def flat(m):
    "every loop straight from bond to bond, so each wire fails at the edge of a die it bonds to"
    for p in m['prof']: p['moves'] = ''
    return m

@pytest.mark.parametrize("path", [TWO, STACK], ids=os.path.basename)
def test_several_die_pass_with_every_wire_checked(path):
    m = drc.rd(path)
    assert [d['name'] for d in m['dies']] == ['D1', 'D2'] and m['die'] is m['dies'][0]
    res, errs = drc.check(m)
    assert errs == [] and (res['wires'], res['pads']) == (86, 99) and set(res['fid']) == {'board', 'D1', 'D2'}
    assert 40 < res['edge'] < 1e9 and 60 < res['gap'] < 1e9 and 0 < res['land'] < 1e9
    _, errs = drc.check(flat(m))
    assert {e.split(':')[0] for e in errs if 'die edge clearance' in e} == {w['name'] for w in m['wires']}

def test_die_to_die_wires_clear_both_die():
    # Side by side: a wire from D1 to D2 leaves D1's edge and comes in over D2's, which is lower. Raise D2 and only those catch.
    m = drc.rd(TWO); d2d = {w['name'] for w in m['wires'] if w['to_kind'] == 'die'}
    assert len(d2d) == 12
    next(s for s in m['stack'] if s['name'] == 'D2')['z'] += 150
    _, errs = drc.check(m)
    assert {e.split(':')[0] for e in errs if e.endswith(' at D2')} == d2d

def test_a_stacked_die_is_turned_and_sits_on_the_other():
    m = drc.rd(STACK); d1, d2 = m['dies']
    assert (d1['rot'], d2['rot']) == (0, 180) and drc.ztop(m, d2) == 530 and drc.zbase(m, d2) == 305
    down = [w for w in m['wires'] if w['frm'].startswith('D2.') and w['to_kind'] == 'die']
    assert down and all(w['to'].startswith('D1.') for w in down)
    d2['rot'] = 0   # the same die, square: its pads aren't under its bonds any more
    _, errs = drc.check(m)
    assert any(e.endswith('first bond off pad ' + down[0]['frm']) for e in errs)

@pytest.mark.parametrize("path", [TWO, STACK], ids=os.path.basename)
def test_each_of_several_die_is_placed(path):
    L = drc.place_limits(drc.rd(path), 4)
    assert set(L) == {'D1', 'D2'}
    assert all(v['shift'] > 1 and v['turn'] > 0.1 and v['blind'] > 0 and v['why'] and v['blind_why'] for v in L.values())

@pytest.mark.parametrize("path", [TWO, STACK], ids=os.path.basename)
def test_several_die_export(path, tmp_path):
    import csv
    ezdxf = pytest.importorskip("ezdxf")
    drc.export(drc.rd(path), str(tmp_path / "x"))
    rows = list(csv.DictReader(open(tmp_path / "x.bondlist.csv", newline="")))
    assert len(rows) == 86 and len(list(ezdxf.readfile(tmp_path / "x.dxf").modelspace())) == 86
    for r, w in zip(rows, wbsvg.load(path).bondlist()):   # what wbsvg's bond list says, heights at the far die's top included
        for k, v in r.items():
            assert str(wbsvg._n(w[k])) == v, (r['wire'], k)
    assert {r['z2_um'] for r in rows if r['to'].startswith('D')} == ({'225'} if path == TWO else {'305'})

def test_a_tolerance_on_each_of_several_die():
    tol = '<g wb:kind="tolerance" wb:applies-to="%s" wb:char="position" wb:tol="30" wb:modifier="CZ" wb:datums=""/>'
    text = open(TWO, encoding="utf-8").read().replace("</svg>", tol % "D1" + tol % "D2" + "</svg>")
    res, errs = drc.check(drc.model(wbsvg.loads(text)))
    assert [e for e in errs if not e.startswith('seal')] == []   # the edit breaks the seal
    assert set(res['place']) == {'D1', 'D2'} and all(P['tol'] == 30 and P['turn'] > 0 for P in res['place'].values())

def turned(deg):
    "example.wb.svg with everything turned deg about the die's centre, unsealed: the die turned, and its wires and lands with it"
    text = re.sub(r'\s+wb:(?:data|drawing)-sha256="[^"]*"', '', open(EX, encoding="utf-8").read())
    i = text.index('>', text.index('<svg')) + 1; j = text.rindex('</svg>')
    return text[:i] + f'<g transform="rotate({deg} 6500 6500)">' + text[i:j] + '</g>' + text[j:]

@pytest.mark.parametrize("deg", [90, 30, -135])
def test_a_turned_die_checks_as_it_did_square(deg):
    r0, _ = drc.check(drc.rd(EX))
    m = drc.model(wbsvg.loads(turned(deg)))
    assert (m['die']['rot'] + deg) % 360 == pytest.approx(0, abs=1e-6)
    r, errs = drc.check(m)
    assert errs == [] and r['seal'] == 'none'
    for k in ('edge', 'gap', 'top', 'length'):
        assert r[k] == pytest.approx(r0[k]), k
    for k in ('turn', 'edge', 'gap'):   # at the edges of the zone too
        assert r['place'][k] == pytest.approx(r0['place'][k]), k
    assert r['land'] <= r0['land'] + 1e-6   # a land turned off square is measured by its box, which can only come closer

def test_a_turned_die_places_as_it_did_square():
    a, b = drc.place_limit(drc.rd(EX), 4), drc.place_limit(drc.model(wbsvg.loads(turned(90))), 4)
    for k in ('shift', 'turn', 'blind'):
        assert b[k] == pytest.approx(a[k], abs=1e-3), k
