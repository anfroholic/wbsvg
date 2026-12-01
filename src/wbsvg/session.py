"""The state wbsvg builds a bond in: the same session the Wire Bond Bench keeps, so the modules ported from it
(wbsvg.model, wbsvg.rules, wbsvg.export) take it as they take the bench's.

    S = new_session()
    S.dies                 # one slot per die, each with its die, placement and regime
    S.die, S.place, ...    # the selected die's, as in the bench: S.die is the slot S.active names
    with_die(S, slot, fn)  # run fn as if that die were selected

The bench's version is newSlot and S at the top of app/js/app.js.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

from ._js import Obj, obj

# The keys that belong to the selected die: S.die is S's active slot's die, and so on.
SLOT_KEYS = frozenset(["die", "place", "padBy", "regime", "numberOffset", "placeNote", "gdsOpts", "netOverride",
                       "dieRemoved", "dieMode", "layers", "art3d"])


def new_slot(id: str, regime: str | None = None) -> Obj:
    "one die: its source, its placement and its regime, as the bench's newSlot makes it"
    return obj(
        id=id, die=None, place=obj(x=0, y=0, rot=0, thick=280, attach=25, on="board", customUm=0, tol=0), padBy={},
        regime=regime or "number", numberOffset=0, placeNote=None,
        gdsOpts=obj(cell=None, padLayer=None, minUm=30, maxUm=300, peripheralOnly=True, corner="auto", dir="ccw",
                    markText="ws_ip__(id|qrcode)", firstKey=None, removed=[], artPx=4096, labelLayer="auto"),
        netOverride={}, dieRemoved=[], dieMode="gds", layers=None,
        art3d=obj(on=True, base="", accent=""),
        gds=obj(lib=None, top=None, file=None, cands=None), artToken=None,
    )


class Session(Obj):
    """The bench's S. The slot keys read and write the active die's slot; S.limits is wbsvg.rules' view of S.rules."""
    __slots__ = ()

    def _slot(self):
        dies, active = dict.get(self, "dies") or [], dict.get(self, "active")
        return next((d for d in dies if d.id == active), dies[0] if dies else None)

    def __getattr__(self, k):
        if k in SLOT_KEYS:
            s = self._slot()
            return s.get(k) if s is not None else None
        if k == "limits":
            from . import rules
            return rules.limits_view(self)
        return Obj.__getattr__(self, k)

    def __setattr__(self, k, v):
        if k in SLOT_KEYS: self._slot()[k] = v
        elif k == "limits":
            from . import rules
            rules.migrate(self, v)
        else: self[k] = v

    def __getitem__(self, k):
        if k in SLOT_KEYS: return self._slot()[k]
        return dict.__getitem__(self, k)

    def get(self, k, default=None):
        if k in SLOT_KEYS:
            s = self._slot()
            return s.get(k, default) if s is not None else default
        return dict.get(self, k, default)


def new_session() -> Session:
    "an empty session, as the bench starts: one die slot, D1, and the default wire types and rules"
    from . import model, rules
    S = Session(
        substrate=None, dies=[new_slot("D1")], active="D1", lands=[], paddle=None, landBy={},
        wires=[], types=model.DEFAULT_TYPES(), typeRules=[], defaultType=model.GENERIC, rules=rules.defaults(),
        bond=obj(mode="inner", mm=0.2), boardWires=[], drawn=[], maxLand=2, landSkip=[], existingDie=None, sidecars={},
        marks=[], fidRole={}, fidDatum=None,
    )
    return S


def with_die(S: Session, d: Obj, fn):
    "run fn() as if die slot d were selected"
    was = S.active
    S.active = d.id
    try:
        return fn()
    finally:
        S.active = was
