"""JavaScript's number rules, for the parts of wbsvg ported from the Wire Bond Bench.

The bench is JavaScript and wbsvg is Python, and both write the same files. Where a number becomes text, or a half
gets rounded, the two languages differ, so the ported modules use these instead of Python's own:

    to_fixed(2.5, 0)  -> "3"      JavaScript's (2.5).toFixed(0); Python's f"{2.5:.0f}" gives "2"
    num(5.0)          -> "5"      JavaScript's String(5); Python's str(5.0) gives "5.0"
    js_round(-2.5)    -> -2       JavaScript's Math.round, which rounds halves up, not to even
    to_number("")     -> 0.0      JavaScript's Number(""), or unary +; NaN where JavaScript gives NaN

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal

NAN = float("nan")


def to_fixed(x, digits: int = 0) -> str:
    "Number.prototype.toFixed: halves round away from zero, on the number's exact binary value"
    x = float(x)
    if math.isnan(x): return "NaN"
    if math.isinf(x): return "Infinity" if x > 0 else "-Infinity"
    if abs(x) >= 1e21: return num(x)
    if x == 0: x = 0.0                       # (-0).toFixed(2) is "0.00"
    q = Decimal(1).scaleb(-digits)
    return format(Decimal(x).quantize(q, rounding=ROUND_HALF_UP), "f")


def num(x) -> str:
    "String(number): the shortest digits that read back the same, in JavaScript's layout"
    if isinstance(x, bool): return "true" if x else "false"
    if isinstance(x, int): return str(x)
    x = float(x)
    if math.isnan(x): return "NaN"
    if math.isinf(x): return "Infinity" if x > 0 else "-Infinity"
    if x == 0: return "0"
    if x == int(x) and abs(x) < 2 ** 53: return str(int(x))
    sign = "-" if x < 0 else ""
    # the shortest digits that read back the same, from repr, laid out again: value = 0.ds * 10^n
    t = Decimal(repr(abs(x))).normalize().as_tuple()
    ds = "".join(map(str, t.digits))
    k = len(ds)
    n = k + t.exponent
    if k <= n <= 21: return sign + ds + "0" * (n - k)
    if 0 < n <= 21: return sign + ds[:n] + "." + ds[n:]
    if -6 < n <= 0: return sign + "0." + "0" * (-n) + ds
    ex = n - 1
    es = ("+" if ex >= 0 else "-") + str(abs(ex))
    return sign + ds[0] + ("." + ds[1:] if k > 1 else "") + "e" + es


def js_round(x) -> float:
    "Math.round: the nearest integer, halves toward +infinity, as a float (it can be -0, as in JavaScript)"
    x = float(x)
    if math.isnan(x) or math.isinf(x): return x
    r = float(math.floor(x + 0.5))
    return -0.0 if r == 0 and (x < 0 or math.copysign(1, x) < 0) else r


def to_number(v) -> float:
    "Number(v), as unary + does it: '' and whitespace are 0, anything unreadable is NaN, and so is None (undefined)"
    if v is None: return NAN
    if isinstance(v, bool): return 1.0 if v else 0.0
    if isinstance(v, (int, float)): return float(v)
    s = str(v).strip()
    if s == "": return 0.0
    try:
        if re.fullmatch(r"[+-]?0[xX][0-9a-fA-F]+", s): return float(int(s, 16))
        if re.fullmatch(r"[+-]?(Infinity)", s): return float(s.replace("Infinity", "inf"))
        if not re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", s): return NAN
        return float(s)
    except ValueError:
        return NAN


def parse_float(v) -> float:
    "parseFloat(v): the longest number at the start of the text, else NaN"
    m = re.match(r"\s*([+-]?(?:Infinity|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?))", str(v))
    if not m: return NAN
    return float(m.group(1).replace("Infinity", "inf"))


def parse_int(v, base: int = 10) -> float:
    "parseInt(v, base): the digits at the start, else NaN"
    m = re.match(r"\s*([+-]?[0-9a-zA-Z]+)", str(v))
    if not m: return NAN
    s, out = m.group(1), ""
    for i, c in enumerate(s):
        if i == 0 and c in "+-": out += c; continue
        try: int(c, base)
        except ValueError: break
        out += c
    try: return float(int(out, base))
    except ValueError: return NAN


def truthy(v) -> bool:
    "JavaScript truthiness: 0, NaN, '', None and False are false; empty lists and dicts are true"
    if v is None or v is False: return False
    if isinstance(v, (int, float)) and not isinstance(v, bool): return not (v == 0 or math.isnan(v))
    if isinstance(v, str): return v != ""
    return True


_NUM = re.compile(r"(\d+)")


def natural_key(s) -> list:
    "a sort key like localeCompare(b, undefined, { numeric: true }): runs of digits compare as numbers"
    return [(0, int(t), "") if t.isdigit() else (1, 0, t.lower()) for t in _NUM.split(str(s)) if t != ""]


class Obj(dict):
    """A JavaScript object: a dict whose keys also read and write as attributes, so ported code reads as the original
    does. o.x is o["x"], and None when there's no x, as undefined is. It is still a dict, so it goes to JSON as it is.

    Keys that are also dict methods (items, keys, values, get, pop, update, copy, clear, setdefault, popitem, fromkeys)
    must be written o["items"]: o.items is the method."""
    __slots__ = ()

    def __getattr__(self, k):
        if k.startswith("__"): raise AttributeError(k)
        return self.get(k)

    def __setattr__(self, k, v):
        self[k] = v

    def __delattr__(self, k):
        self.pop(k, None)

    def __copy__(self):
        return type(self)(self)


def obj(*a, **kw) -> Obj:
    "a new Obj, as {...} in JavaScript: obj(x=1, y=2), or obj(some_dict, z=3) for {...someDict, z: 3}"
    o = Obj()
    for d in a:
        if d: o.update(d)
    o.update(kw)
    return o


def wrap(v):
    "data read from JSON, with every dict in it made an Obj"
    if isinstance(v, dict) and not isinstance(v, Obj): return Obj((k, wrap(x)) for k, x in v.items())
    if isinstance(v, Obj): 
        for k, x in v.items(): v[k] = wrap(x)
        return v
    if isinstance(v, list): return [wrap(x) for x in v]
    return v


def hypot(*xs) -> float:
    """Math.hypot as V8 works it out (scaled by the largest, Kahan-summed squares), so the last bit agrees. Python's
    math.hypot differs from it in the last bit for about a third of inputs, which is enough to change a rounded digit."""
    m, nan = 0.0, False
    for x in xs:
        x = float(x)
        if x != x: nan = True
        elif abs(x) > m: m = abs(x)
    if m == math.inf: return math.inf
    if nan: return math.nan
    if m == 0: return 0.0
    s = comp = 0.0
    for x in xs:
        n = abs(float(x)) / m
        summand = n * n - comp
        pre = s + summand
        comp = (pre - s) - summand
        s = pre
    return math.sqrt(s) * m
