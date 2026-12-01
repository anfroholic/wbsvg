"""The design rules: the one table of DRC rule defaults, with where each number comes from, and a session's own
values and switches for them. wbsvg.model's checks read their limits here.

    S.rules = rules.defaults()            # { id: { value, on } }, as a new session has it
    rules.value(S, "wireGap")             # 60, in µm; rules.on(S, "globTop") is False until someone sets a glob top
    rules.get(S, "padMin")                # the table row, with this session's value, switch, tier and source
    rules.decorate(S, check_list)         # each check gets its rule, tier and switch: off means off
    text = rules.export_json(S); rules.import_json(S, text)
    rules.limits_view(S)                  # S.limits: the five limits old sessions held, read and written through S.rules

Nobody here has bonded anything, so every number carries its tier: a placeholder must never read as a standard. The
rule set is optional. A session or a third party can switch any rule off, or replace the lot from a JSON file.

A port of app/js/rules.js. The table is the same JSON, copied from between its BEGIN and END RULES JSON markers.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import json
import math

from ._js import Obj, num, obj, to_number, truthy

# BEGIN RULES JSON. Plain JSON, copied from app/js/rules.js: a test checks the two are the same.
_TABLE_JSON = r"""
[
  {"id": "lengthMax", "key": "W1", "group": "Wire", "name": "Wire length, longest", "value": 6, "unit": "mm", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "Straight distance from first bond to second bond, in plan. The wire itself is longer by its loop.",
   "affects": "Every wire, including wires left to the bonder, whose length is an estimate.",
   "condition": "Standard service for 25 µm Au ball. Their table gives 4.5, 5.0, 6.0, 7.0 mm for 17.5, 20, 25, 33 µm wire.", "short": "25 µm Au ball; scales with wire",
   "source": "Europractice ASIC packaging rules 2024", "url": "https://europractice-ic.com/wp-content/uploads/2020/06/ASIC_Prototype_Packaging_Design_Rules_2024.pdf"},
  {"id": "lengthPerD", "key": "W2", "group": "Wire", "name": "Wire span per wire diameter", "value": 100, "unit": "× d", "tier": "thumb", "level": "warn", "enforce": "specified",
   "meaning": "Span no longer than this many wire diameters: the 100-D rule, against sag and sweep.",
   "affects": "Wires of a type with a diameter. 25 µm wire gives 2.5 mm.",
   "condition": "Molded packages, where mold flow sweeps wires. Shorter than Europractice's 6 mm for 25 µm.", "short": "molded packages; sag and sweep",
   "source": "US patent 5,923,092 (100-D rule)", "url": "https://patents.google.com/patent/US5923092A/en"},
  {"id": "angleMax", "key": "W3", "group": "Wire", "name": "Wire angle from pad normal", "value": 45, "unit": "°", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "Angle between the wire, in plan, and the line square to the die edge through the pad.",
   "affects": "Every wire.",
   "condition": "Europractice rule 10. Non-standard wire is 'to be discussed'.", "short": "25 µm Au ball",
   "source": "Europractice ASIC packaging rules 2024", "url": "https://europractice-ic.com/wp-content/uploads/2020/06/ASIC_Prototype_Packaging_Design_Rules_2024.pdf"},
  {"id": "crossings", "key": "W4", "group": "Wire", "name": "Wires crossing in plan", "value": 0, "unit": "wires", "tier": "vendor", "level": "fail", "enforce": "all",
   "meaning": "How many wires may cross another in plan, between wires from one die to the board.",
   "affects": "Every wire.",
   "condition": "Europractice: not allowed. MIL-STD-883 allows crossings in multi-tier packages at 2 wire diameters clearance.", "short": "single tier",
   "source": "Europractice ASIC packaging rules 2024", "url": "https://europractice-ic.com/wp-content/uploads/2020/06/ASIC_Prototype_Packaging_Design_Rules_2024.pdf"},
  {"id": "wireGap", "key": "W5", "group": "Wire", "name": "Wire to wire gap, plan", "value": 60, "unit": "µm", "tier": "placeholder", "level": "warn", "enforce": "all",
   "meaning": "Smallest plan-view distance between the centrelines of two wires that share no end.",
   "affects": "Every wire. Plan view only, so it ignores loop height.",
   "condition": "Ours. CERN's bond lab bonds 25 µm wire at 60 µm pitch, which is a pitch, not a gap.", "short": "ours; no source for a gap",
   "source": "This repo", "url": ""},
  {"id": "wireGapPerD", "key": "W6", "group": "Wire", "name": "Wire to wire separation per diameter", "value": 2, "unit": "× d", "tier": "standard", "level": "warn", "enforce": "specified",
   "meaning": "Gap between wire surfaces, as a multiple of the larger wire diameter.",
   "affects": "Pairs where both wires have a diameter. Plan view, which is conservative.",
   "condition": "MIL-STD-883 TM 2010 3.2.2a, class S. Class B is 1 × d. It is an inspection criterion, in any view.", "short": "class S; class B is 1 × d",
   "source": "MIL-STD-883G TM 2010.11", "url": "https://q-tech.com/wp-content/uploads/STD-883-2010.pdf"},
  {"id": "edgeClear", "key": "S1", "group": "Height", "name": "Loop clearance over die edge", "value": 40, "unit": "µm", "tier": "placeholder", "level": "fail", "enforce": "specified",
   "meaning": "Height of the wire above the die edge it crosses, or above any other die it passes over.",
   "affects": "Wires of a type with a loop.",
   "condition": "Ours, from the wirebond.svg example. MIL-STD-883 TM 2017 asks 1 mil (25 µm) within 5 mil of a ball bond.", "short": "ours",
   "source": "This repo", "url": ""},
  {"id": "edgeClearPerD", "key": "S2", "group": "Height", "name": "Die edge clearance per diameter", "value": 2, "unit": "× d", "tier": "standard", "level": "warn", "enforce": "specified",
   "meaning": "Clearance over the die edge as a multiple of the wire diameter.",
   "affects": "Wires of a type with a loop and a diameter.",
   "condition": "MIL-STD-883 TM 2017 3.1.6b, past the first 5 mil (ball) or 10 mil (wedge), to an unpassivated conductive die edge.", "short": "past 5 mil from the bond",
   "source": "MIL-STD-883G TM 2017.8", "url": "https://q-tech.com/wp-content/uploads/STD-883-2017.pdf"},
  {"id": "loopMax", "key": "S3", "group": "Height", "name": "Loop height, highest", "value": 2540, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "specified",
   "meaning": "Top of the loop above the board surface.",
   "affects": "Wires of a type with a loop.",
   "condition": "Samtec fine pitch wire bond table, dimension H, maximum wire height.", "short": "maximum, any wire",
   "source": "Samtec precision die attach design guide 2017", "url": "https://suddendocs.samtec.com/literature/advanced-package-design-guidlines.pdf"},
  {"id": "globTop", "key": "S4", "group": "Height", "name": "Glob top height", "value": 600, "unit": "µm", "tier": "vendor", "level": "fail", "on": false, "enforce": "specified",
   "meaning": "Your glob top's height above the board. Every loop top must sit under it. Off when there is no glob top.",
   "affects": "Wires of a type with a loop, and the die stack.",
   "condition": "Samtec's maximum encapsulation thickness, board surface to top. Set your own.", "short": "Samtec maximum; set yours",
   "source": "Samtec precision die attach design guide 2017", "url": "https://suddendocs.samtec.com/literature/advanced-package-design-guidlines.pdf"},
  {"id": "globCover", "key": "S5", "group": "Height", "name": "Glob top cover over loop", "value": 175, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "specified",
   "meaning": "Encapsulant thickness over the top of the highest loop. Runs only when the glob top height is on.",
   "affects": "Wires of a type with a loop.",
   "condition": "Samtec package encapsulation table, dimension D.", "short": "organic substrate",
   "source": "Samtec precision die attach design guide 2017", "url": "https://suddendocs.samtec.com/literature/advanced-package-design-guidlines.pdf"},
  {"id": "padMin", "key": "P1", "group": "Die pad", "name": "Die pad opening, smallest side", "value": 55, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "Short side of each die pad that has a wire.",
   "affects": "Every wired pad. Quoted for 25 µm wire, so only a guide for a wire left to the bonder.",
   "condition": "25 µm Au ball. Their table gives 40, 46, 55, 70 µm for 17.5, 20, 25, 33 µm wire.", "short": "25 µm Au ball; scales with wire",
   "source": "Europractice ASIC packaging rules 2024", "url": "https://europractice-ic.com/wp-content/uploads/2020/06/ASIC_Prototype_Packaging_Design_Rules_2024.pdf"},
  {"id": "padPerD", "key": "P2", "group": "Die pad", "name": "Die pad opening per wire diameter", "value": 3, "unit": "× d", "tier": "vendor", "level": "warn", "enforce": "specified",
   "meaning": "Short side of the pad as a multiple of the wire diameter.",
   "affects": "Pads with a wire of a type with a diameter.",
   "condition": "STFC, gold ball bonding. Stricter than Europractice, whose table works out near 2.2 × d.", "short": "Au ball; Europractice ≈ 2.2 × d",
   "source": "STFC Interconnect Lab guidelines", "url": "https://indico.global/event/1886/contributions/31130/attachments/15938/25564/Wire%20bond%20requirement10.pdf"},
  {"id": "padMax", "key": "P3", "group": "Die pad", "name": "Die pad opening, largest side", "value": 300, "unit": "µm", "tier": "placeholder", "level": "warn", "enforce": "all",
   "meaning": "Long side of each wired pad. A big pad bonds fine; this flags a shape that may have been read as a pad by mistake.",
   "affects": "Every wired pad.",
   "condition": "Ours: the pad finder's default upper size. A sanity check on pad finding, not a bonding limit.", "short": "ours; pad-finding sanity check",
   "source": "This repo", "url": ""},
  {"id": "padPitch", "key": "P4", "group": "Die pad", "name": "Die pad pitch", "value": 65, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "Centre to centre distance from each wired pad to the nearest other wired pad on the same die.",
   "affects": "Every wired pad.",
   "condition": "25 µm Au ball. Their table gives 50, 56, 65, 80 µm for 17.5, 20, 25, 33 µm wire.", "short": "25 µm Au ball; scales with wire",
   "source": "Europractice ASIC packaging rules 2024", "url": "https://europractice-ic.com/wp-content/uploads/2020/06/ASIC_Prototype_Packaging_Design_Rules_2024.pdf"},
  {"id": "bondsPerPad", "key": "P5", "group": "Die pad", "name": "Bonds on one pad or land", "value": 2, "unit": "bonds", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "How many wire ends may land on one die pad or one land.",
   "affects": "Every wire.",
   "condition": "Europractice: maximum wires per package finger or pad.", "short": "per pad or finger",
   "source": "Europractice ASIC packaging rules 2024", "url": "https://europractice-ic.com/wp-content/uploads/2020/06/ASIC_Prototype_Packaging_Design_Rules_2024.pdf"},
  {"id": "multiPad", "key": "P6", "group": "Die pad", "name": "Spacing of bonds on one die pad", "value": 75, "unit": "µm", "tier": "placeholder", "level": "warn", "enforce": "all",
   "meaning": "Centre to centre distance between two bonds on one die pad. Where nobody set the positions, whether the pad's long side has room for them.",
   "affects": "Pads with more than one wire.",
   "condition": "Ours: one ball of 3 × d for 25 µm wire. MIL-STD-883 lets a bond shrink its neighbour's width by up to 25%.", "short": "ours; one 25 µm ball width",
   "source": "This repo", "url": ""},
  {"id": "landMin", "key": "L1", "group": "Land", "name": "Land, smallest side", "value": 100, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "Short side of each land that has a wire.",
   "affects": "Every wired land.",
   "condition": "Samtec wire bond pad, organic substrate. Ceramic is 75 µm.", "short": "organic; ceramic 75 µm",
   "source": "Samtec precision die attach design guide 2017", "url": "https://suddendocs.samtec.com/literature/advanced-package-design-guidlines.pdf"},
  {"id": "landPitch", "key": "L2", "group": "Land", "name": "Land pitch", "value": 200, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "Centre to centre distance from each wired land to the nearest other land.",
   "affects": "Every wired land.",
   "condition": "Samtec wire bond pad pitch, organic substrate. Ceramic is 150 µm.", "short": "organic; ceramic 150 µm",
   "source": "Samtec precision die attach design guide 2017", "url": "https://suddendocs.samtec.com/literature/advanced-package-design-guidlines.pdf"},
  {"id": "landToDie", "key": "L3", "group": "Land", "name": "Die edge to land", "value": 375, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "Plan distance from the die outline to the nearest edge of each wired land, or twice the die thickness if that is more.",
   "affects": "Every wire to a land. Die thickness is assumed unless you set it.",
   "condition": "Samtec dimension F: 375 µm or 2 × die thickness, whichever is greater. Assumes no ground plane for die attach.", "short": "or 2 × die thickness",
   "source": "Samtec precision die attach design guide 2017", "url": "https://suddendocs.samtec.com/literature/advanced-package-design-guidlines.pdf"},
  {"id": "multiLand", "key": "L4", "group": "Land", "name": "Spacing of bonds on one land", "value": 300, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "Centre to centre distance between two bonds on one land. Where nobody set the positions, whether the land's long side has room for them.",
   "affects": "Lands with more than one wire.",
   "condition": "CERN bond lab: minimum preferable in-line distance between two bonds; tool and loop dependent.", "short": "in line; tool dependent",
   "source": "CERN bond lab recommendations", "url": "https://bondlab.web.cern.ch/Recommendations.html"},
  {"id": "damToLand", "key": "L5", "group": "Land", "name": "Glob top dam to land", "value": 300, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "no",
   "why": "No dam is drawn in the substrate data yet.",
   "meaning": "Plan distance from the glob top dam to the outer edge of the lands.",
   "affects": "Nothing yet.",
   "condition": "Samtec package encapsulation table: dam width 300 µm, dam to wire bond lead edge 300 µm.", "short": "organic substrate",
   "source": "Samtec precision die attach design guide 2017", "url": "https://suddendocs.samtec.com/literature/advanced-package-design-guidlines.pdf"},
  {"id": "dieToDie", "key": "D1", "group": "Die", "name": "Die to die, side by side", "value": 250, "unit": "µm", "tier": "vendor", "level": "warn", "enforce": "all",
   "meaning": "Plan distance between the outlines of two die that do not overlap.",
   "affects": "Sessions with more than one die.",
   "condition": "Europractice die to die distance, minimum.", "short": "minimum",
   "source": "Europractice ASIC packaging rules 2024", "url": "https://europractice-ic.com/wp-content/uploads/2020/06/ASIC_Prototype_Packaging_Design_Rules_2024.pdf"},
  {"id": "stackStep", "key": "D2", "group": "Die", "name": "Stacked die step to a bonded pad", "value": 250, "unit": "µm", "tier": "placeholder", "level": "warn", "enforce": "all",
   "meaning": "Plan distance from a bonded pad on a lower die to the edge of a die stacked above it.",
   "affects": "Sessions with a die on another die.",
   "condition": "Ours: no source found. Borrowed from Europractice's side-by-side die to die distance.", "short": "ours; no source found",
   "source": "This repo", "url": ""},
  {"id": "keepout", "key": "K1", "group": "Keepout", "name": "Keepout to parts with height", "value": 45, "unit": "°", "tier": "vendor", "level": "warn", "enforce": "no",
   "why": "The app has no component heights yet.",
   "meaning": "Nothing may rise above a 45° line up and out from each bond, so the bond head fits. A part of height h stays about h away.",
   "affects": "Nothing yet.",
   "condition": "STFC: 'need at least 45 degree angle clearance on all sides'. CERN adds half the capillary tip diameter.", "short": "plus half the tool tip",
   "source": "STFC Interconnect Lab guidelines", "url": "https://indico.global/event/1886/contributions/31130/attachments/15938/25564/Wire%20bond%20requirement10.pdf"},
  {"id": "ballSize", "key": "B1", "group": "Bond", "name": "Ball bond diameter", "value": 2, "unit": "× d", "tier": "standard", "level": "warn", "enforce": "no",
   "why": "The app has no bond footprint, only a bond point.",
   "meaning": "Smallest ball diameter as a multiple of the wire diameter. The largest is 5 × d.",
   "affects": "Nothing yet. It sizes pads and bond spacing.",
   "condition": "MIL-STD-883 TM 2010 3.2.1.1a: reject below 2.0 × d or above 5.0 × d, gold ball.", "short": "to 5 × d; gold ball",
   "source": "MIL-STD-883G TM 2010.11", "url": "https://q-tech.com/wp-content/uploads/STD-883-2010.pdf"},
  {"id": "wedgeWidth", "key": "B2", "group": "Bond", "name": "Wedge bond width", "value": 1.2, "unit": "× d", "tier": "standard", "level": "warn", "enforce": "no",
   "why": "The app has no bond footprint, only a bond point.",
   "meaning": "Smallest ultrasonic wedge width as a multiple of the wire diameter. Largest 3 × d; length 1.5 to 6 × d.",
   "affects": "Nothing yet. It sizes pads and lands for wedge bonds.",
   "condition": "MIL-STD-883 TM 2010 3.2.1.2a, ultrasonic wedge. Thermosonic is 1.5 to 3 × d.", "short": "ultrasonic; to 3 × d",
   "source": "MIL-STD-883G TM 2010.11", "url": "https://q-tech.com/wp-content/uploads/STD-883-2010.pdf"},
  {"id": "bondInPad", "key": "B3", "group": "Bond", "name": "Bond inside the pad opening", "value": 75, "unit": "%", "tier": "standard", "level": "warn", "enforce": "no",
   "why": "The app has no bond footprint. It checks that the bond point is on the pad instead.",
   "meaning": "Share of the bond's area that must sit inside the unglassivated pad opening.",
   "affects": "Nothing yet.",
   "condition": "MIL-STD-883 TM 2010 3.2.1.4a, class S. Class B is 50%.", "short": "class S; class B 50%",
   "source": "MIL-STD-883G TM 2010.11", "url": "https://q-tech.com/wp-content/uploads/STD-883-2010.pdf"}
]
"""
# END RULES JSON

TABLE = [Obj(r) for r in json.loads(_TABLE_JSON)]

TIERS = obj(
    standard=obj(label="Standard", short="STD", what="Read in a published standard"),
    vendor=obj(label="Vendor guide", short="VENDOR", what="Read in a packaging house, vendor or bonding lab guide"),
    thumb=obj(label="Rule of thumb", short="THUMB", what="Read as a rule of thumb in a published source"),
    placeholder=obj(label="Placeholder", short="PLACEHOLDER", what="Ours. No source: change it"),
)
BY_ID = {r.id: r for r in TABLE}
# Old sessions held five limits. Each is now a rule; S.limits stays as a view onto them, so older code keeps working.
LIMIT_KEYS = obj(lengthMm="lengthMax", angleDeg="angleMax", gapUm="wireGap", edgeUm="edgeClear", moldUm="globTop")
# The checks that existed before the rules, by their check id.
CHECK_RULE = obj(length="lengthMax", angle="angleMax", cross="crossings", gap="wireGap", edge="edgeClear",
                 padsize="padMin", pitch="padPitch", mold="globTop")


def _default_on(r) -> bool:
    return r.get("on") is not False


def _plus(v) -> float:
    "unary + on a value read from JSON, where None is null, and +null is 0"
    return 0.0 if v is None else to_number(v)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def defaults() -> Obj:
    "a session's rule set: { id: { value, on } }, plus tier and source when a file named its own"
    o = Obj()
    for r in TABLE: o[r.id] = obj(value=r.value, on=_default_on(r))
    return o


def normalise(src) -> Obj:
    o = defaults()
    if not isinstance(src, dict): return o
    for id in list(o.keys()):
        s = src.get(id)
        if s is None: continue
        if _is_num(s):
            o[id]["value"] = s
            continue
        if not isinstance(s, dict): continue
        if "value" in s and s["value"] != "" and math.isfinite(_plus(s["value"])): o[id]["value"] = _plus(s["value"])
        if isinstance(s.get("on"), bool): o[id]["on"] = s["on"]
        tier = s.get("tier")
        if isinstance(tier, str) and tier in TIERS: o[id]["tier"] = tier
        if truthy(s.get("source")):
            v = s["source"]
            o[id]["source"] = (v if isinstance(v, str) else num(v) if _is_num(v) else str(v))[:200]
    return o


def _state(S, id):
    if not isinstance(S.rules, dict): S.rules = defaults()
    if not truthy(S.rules.get(id)): S.rules[id] = defaults().get(id)
    return S.rules[id]


def get(S, id) -> Obj:
    "everything about one rule as this session has it: the table row, its value and switch, and whose number it is now"
    r, s = BY_ID[id], _state(S, id)
    changed = s.get("value") != r.value
    return obj(r, **{"value": s.get("value"), "on": s.get("on"), "def": r.value, "changed": changed,
                     "tier": s.get("tier") if truthy(s.get("tier")) else r.tier,
                     "source": s.get("source") if truthy(s.get("source")) else r.source,
                     "fromFile": truthy(s.get("source"))})


def on(S, id):
    return _state(S, id).get("on")


def value(S, id):
    return _state(S, id).get("value")


class LimitsView(Obj):
    """S.limits: lengthMm, angleDeg, gapUm, edgeUm and moldUm, read from and written to S.rules, as the getters and
    setters the bench's rules.attach defines. moldUm reads 0 while the glob top is off. Any other key is kept here."""
    __slots__ = ("_S",)

    def __init__(self, S):
        object.__setattr__(self, "_S", S)
        super().__init__()
        self._sync()

    def _sync(self):
        for k in LIMIT_KEYS: dict.__setitem__(self, k, self._read(k))

    def _read(self, k):
        S, id = self._S, LIMIT_KEYS[k]
        if k == "moldUm": return value(S, id) if truthy(on(S, id)) else 0
        return value(S, id)

    def __getattr__(self, k):
        if k.startswith("__"): raise AttributeError(k)
        return self._read(k) if k in LIMIT_KEYS else dict.get(self, k)

    def __setattr__(self, k, v):
        self[k] = v

    def __getitem__(self, k):
        if k in LIMIT_KEYS: return self._read(k)
        return dict.__getitem__(self, k)

    def __setitem__(self, k, v):
        if k in LIMIT_KEYS:
            _set_limit(self._S, k, v)
            self._sync()
        else: dict.__setitem__(self, k, v)

    def get(self, k, default=None):
        return self[k] if k in self else default

    def __iter__(self):
        self._sync()
        return dict.__iter__(self)

    def keys(self):
        self._sync()
        return dict.keys(self)

    def items(self):
        self._sync()
        return dict.items(self)

    def values(self):
        self._sync()
        return dict.values(self)

    def copy(self):
        return Obj(self.items())

    __copy__ = copy


def limits_view(S) -> LimitsView:
    "S.limits, a view over S.rules. Assigning S.limits, as old sessions and Start over do, is migrate(S, v)"
    if not truthy(S.rules): S.rules = defaults()
    return LimitsView(S)


def attach(S):
    """The bench's attach defines S.limits on S. wbsvg.session.Session routes S.limits to limits_view already, so this
    only makes sure S has its rules."""
    if not truthy(S.rules): S.rules = defaults()


def _set_limit(S, k, v):
    s = _state(S, LIMIT_KEYS[k])
    v = _plus(v)
    if not math.isfinite(v): return
    if k == "moldUm":
        if v > 0:
            s["value"] = v
            s["on"] = True
        else: s["on"] = False
    else: s["value"] = v


def migrate(S, limits):
    if not isinstance(limits, dict): return
    for k in LIMIT_KEYS:
        if k in limits: _set_limit(S, k, limits[k])


def decorate(S, list_):
    "checks carry their rule. Off means off; a tripped placeholder warns and never fails, so it can't read as an established violation"
    for c in list_:
        id = c.rule if truthy(c.rule) else (c.limitKey if c.limitKey in BY_ID else CHECK_RULE.get(c.id))
        if not id or id not in BY_ID: continue
        g = get(S, id)
        c.rule = id
        c.tier = g.tier
        c.source = g.source
        c.ruleKey = g.key
        if not truthy(g.on):
            c.status = "off"
            c.value = "off in DRC rules"
            c.wires = []
            c.notChecked = 0
            continue
        if c.status == "fail" or c.status == "warn": c.status = "warn" if g.tier == "placeholder" else g.level
    return list_


def not_enforced() -> list:
    return [r for r in TABLE if r.enforce == "no"]


def _stringify(v, indent: int = 1, at: str = "") -> str:
    "JSON.stringify(v, null, indent), with numbers written as JavaScript writes them"
    if v is None or (isinstance(v, float) and not math.isfinite(v)): return "null"
    if isinstance(v, bool): return "true" if v else "false"
    if isinstance(v, (int, float)): return num(v)
    if isinstance(v, str): return json.dumps(v, ensure_ascii=False)
    inner = at + " " * indent
    if isinstance(v, (list, tuple)):
        if not v: return "[]"
        return "[\n" + ",\n".join(inner + _stringify(x, indent, inner) for x in v) + "\n" + at + "]"
    if isinstance(v, dict):
        if not v: return "{}"
        return "{\n" + ",\n".join(inner + json.dumps(str(k), ensure_ascii=False) + ": " + _stringify(x, indent, inner)
                                   for k, x in v.items()) + "\n" + at + "}"
    return json.dumps(v)


def export_json(S) -> str:
    from . import brand
    rows = []
    for r in TABLE:
        g = get(S, r.id)
        rows.append(obj(id=r.id, key=r.key, name=r.name, value=g.value, unit=r.unit, on=g.on, tier=g.tier, source=g.source,
                        url="" if g.fromFile else r.url, condition=r.condition, default=r.value))
    return _stringify(obj(format="wbsvg-drc-rules", version=1, made_with=brand.BRAND.credit,
                          note="Wire bond DRC rules from Wire Bond Bench. Edit value and on, and add a source and tier (standard, vendor, thumb, placeholder) for any number you give.",
                          rules=rows), 1)


def import_json(S, text: str) -> Obj:
    "takes this app's own file, a list of { id, value, on }, or a plain { id: value } map. Unknown ids are reported and left out"
    data = json.loads(text)
    if isinstance(data, list): lst = data
    elif isinstance(data, dict) and isinstance(data.get("rules"), list): lst = data["rules"]
    else: lst = None
    map_ = {}
    unknown = []
    if lst is not None:
        for r in lst:
            rid = r.get("id") if isinstance(r, dict) else None
            if isinstance(r, dict) and isinstance(rid, str) and rid in BY_ID: map_[rid] = r
            else: unknown.append(rid if isinstance(r, dict) else (None if truthy(r) else r))
    else:
        src = data.get("rules") if isinstance(data, dict) and truthy(data.get("rules")) else data
        if isinstance(src, dict):
            for k, v in src.items():
                if k in BY_ID: map_[k] = v
                elif k not in ("format", "version", "note", "made_with"): unknown.append(k)
    # A file's tier is kept only where it gives a source too, and a value from the file that matches our default keeps our source.
    for id, r in map_.items():
        if isinstance(r, dict) and truthy(r.get("source")) and r.get("source") == BY_ID[id].source:
            r.pop("source", None)
            r.pop("tier", None)
        if isinstance(r, dict) and not truthy(r.get("source")): r.pop("tier", None)
        # Someone else's number with a source but no tier we know reads as a vendor guide: it is theirs, not ours.
        if isinstance(r, dict) and truthy(r.get("source")) and not (isinstance(r.get("tier"), str) and r.get("tier") in TIERS):
            r["tier"] = "vendor"
    S.rules = normalise(obj(S.rules, map_))
    return obj(count=len(map_), unknown=[u for u in unknown if truthy(u)])
