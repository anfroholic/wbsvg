"""The seal: two SHA-256 digests on a .wb.svg's root that say whether it was changed after it was written.

wb:data-sha256 covers what a reader reads, and wb:drawing-sha256 everything drawn. SPEC.md, Seal, has the canonical
form; this is the same as app/js/seal.js and seal_digests() in tools/drc.py, and must stay so.
It isn't a signature. Anyone with this file can work the digests out again, so it catches a file edited in Inkscape or
a text editor and passed on, not someone who means to hide a change.

    text = stamp(text)                  # the file's text with its seal, replacing any it had; nothing else changes
    check(parse(text))                  # 'none', 'intact', 'drawing changed' or 'data changed'
    data, drawing = digests(root)       # for an xml.etree (or lxml) root element

The bench works on the page's DOM; this works on xml.etree, which drops comments and processing instructions as the
digests do. Ports app/js/seal.js.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET

SVGNS, WBNS, XLNS = "http://www.w3.org/2000/svg", "urn:wbsvg:0.2", "http://www.w3.org/1999/xlink"
SEAL = ["data-sha256", "drawing-sha256"]


def sha256(s) -> str:
    "SHA-256 of a string's UTF-8, as hex. A lone surrogate counts as U+FFFD, as TextEncoder makes it."
    return hashlib.sha256(re.sub("[\ud800-\udfff]", "�", str(s)).encode("utf-8")).hexdigest()


def ws(s) -> str:
    return re.sub(r"[ \t\n\r]+", " ", "" if s is None else str(s)).strip(" ")


def _line(depth, k, at, txt):
    # JSON.stringify's layout: no spaces, nothing but control characters, quotes and backslashes escaped
    return json.dumps([depth, k, [x for a in sorted(at, key=_utf16) for x in (a, at[a])], txt], ensure_ascii=False,
                      separators=(",", ":"))


def _utf16(s):
    "a sort key in JavaScript's order, by UTF-16 code units"
    return s.encode("utf-16-be")


def digests(root) -> list:
    """[data, drawing] for a parsed .wb.svg's root element. One line per element, in document order, as JSON
    [depth, name, [attr, value, ...] sorted by attr, text]. A seal the file already carries is left out."""
    data, draw = [], []

    def walk(e, depth, in_data):
        if not isinstance(e.tag, str) or not e.tag.startswith("{" + SVGNS + "}"): return
        k = e.tag.split("}", 1)[1]
        if k == "metadata" or (k == "defs" and not any(isinstance(c.tag, str) for c in e)): return   # provenance, and the empty defs editors add
        at = {}
        for a, v in e.attrib.items():
            if a.startswith("{"):
                ns, l = a[1:].split("}", 1)
                if ns == WBNS:
                    if depth == 0 and l in SEAL: continue
                    name = "wb:" + l
                elif ns == XLNS and l == "href": name = "href"
                else: continue
            else:
                if a == "id": continue
                name = a
            at[name] = ws(v)
        # its own text, CDATA included: the text before its first child and after each
        txt = ws((e.text or "") + "".join(c.tail or "" for c in e))
        draw.append(_line(depth, k, at, txt))
        in_data = in_data or "wb:kind" in at
        if depth == 0: data.append(_line(0, k, {a: v for a, v in at.items() if a.startswith("wb:")}, ""))
        elif in_data and k not in ("title", "desc"):
            data.append(_line(depth, k, {a: v for a, v in at.items() if a not in ("class", "style")}, txt))
        for c in e: walk(c, depth + 1, in_data)

    walk(root, 0, False)
    return [sha256("\n".join(data)), sha256("\n".join(draw))]


def parse(text):
    "the root element of a .wb.svg's text"
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError("This file isn't well-formed SVG.") from e


def stamp(text) -> str:
    "The file's text with its seal at the end of the root's start tag, replacing any it had. Nothing else changes."
    d, g = digests(parse(text))
    return re.sub(r"(<svg\b[^>]*?)(\s*/?>)", lambda m: re.sub(r'\s+wb:(?:data|drawing)-sha256="[^"]*"', "", m[1])
                  + f' wb:data-sha256="{d}" wb:drawing-sha256="{g}"' + m[2], text, count=1)


def check(root) -> str:
    "What a root element's seal says: 'none', 'intact', 'drawing changed' or 'data changed'."
    d, g = root.get("{%s}%s" % (WBNS, SEAL[0])), root.get("{%s}%s" % (WBNS, SEAL[1]))
    if not d and not g: return "none"
    D, G = digests(root)
    return "data changed" if d != D else "drawing changed" if g != G else "intact"
