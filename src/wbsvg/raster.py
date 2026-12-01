"""A picture in memory, in place of the browser's canvas: what wbsvg.gds draws a die's artwork into, and what
wbsvg.export reads it from for the footprint image, the .wb.svg and the 3D die.

    r = Raster(400, 300)                   # opaque black
    r.data                                 # bytearray, RGBA, row by row from the top
    r.pixel(x, y)                          # (r, g, b, a)
    r.resized(200, 150)                    # a smaller copy, each pixel the average of the ones it covers
    r.png()                                # the picture as PNG bytes

Standard library only, so it is slow on a big picture: the bench draws at 4096 pixels, and wbsvg draws smaller.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
"""
from __future__ import annotations

import struct
import zlib


class Raster:
    __slots__ = ("width", "height", "data")

    def __init__(self, width: int, height: int, data: bytearray | None = None):
        self.width, self.height = int(width), int(height)
        self.data = data if data is not None else bytearray(b"\x00\x00\x00\xff" * (self.width * self.height))
        if len(self.data) != self.width * self.height * 4: raise ValueError("RGBA data is the wrong size for the picture")

    def pixel(self, x: int, y: int) -> tuple:
        i = (y * self.width + x) * 4
        return tuple(self.data[i:i + 4])

    def rows(self, r0: int, n: int) -> memoryview:
        "rows r0 to r0 + n, as getImageData would give them: RGBA bytes, row by row"
        w4 = self.width * 4
        return memoryview(self.data)[r0 * w4:(r0 + n) * w4]

    def resized(self, w: int, h: int) -> "Raster":
        "a copy at w by h, each pixel the area-weighted average of the pixels it covers, as a browser shrinks a picture"
        w, h = max(1, int(w)), max(1, int(h))
        if (w, h) == (self.width, self.height): return Raster(w, h, bytearray(self.data))
        W, H, src = self.width, self.height, self.data
        sx, sy = W / w, H / h
        out = bytearray(w * h * 4)

        def spans(n_out, scale, n_in):
            res = []
            for o in range(n_out):
                a, b = o * scale, min(n_in, (o + 1) * scale)
                parts, i = [], int(a)
                while i < b and i < n_in:
                    lo, hi = max(a, i), min(b, i + 1)
                    if hi > lo: parts.append((i, hi - lo))
                    i += 1
                res.append(parts)
            return res

        xs, ys = spans(w, sx, W), spans(h, sy, H)
        for r, yparts in enumerate(ys):
            # each output row: the weighted sum of its input rows, then of each output pixel's columns
            acc = [0.0] * (W * 4)
            tw = 0.0
            for y, wy in yparts:
                row = src[y * W * 4:(y + 1) * W * 4]
                for i in range(W * 4): acc[i] += row[i] * wy
                tw += wy
            o = r * w * 4
            for c, xparts in enumerate(xs):
                s0 = s1 = s2 = s3 = t = 0.0
                for x, wx in xparts:
                    i = x * 4
                    s0 += acc[i] * wx; s1 += acc[i + 1] * wx; s2 += acc[i + 2] * wx; s3 += acc[i + 3] * wx; t += wx
                t *= tw
                out[o:o + 4] = bytes((int(s0 / t + 0.5), int(s1 / t + 0.5), int(s2 / t + 0.5), int(s3 / t + 0.5)))
                o += 4
        return Raster(w, h, out)

    @classmethod
    def from_png(cls, data: bytes) -> "Raster":
        "read an 8-bit PNG, as KiCad embeds a footprint's picture: grey, RGB, palette, with or without alpha; not interlaced"
        if data[:8] != b"\x89PNG\r\n\x1a\n": raise ValueError("not a PNG")
        o, idat, plte, trns = 8, [], b"", b""
        w = h = depth = ctype = inter = 0
        while o < len(data):
            n, tag = struct.unpack_from(">I4s", data, o)
            body = data[o + 8:o + 8 + n]
            o += 12 + n
            if tag == b"IHDR": w, h, depth, ctype, _, _, inter = struct.unpack(">IIBBBBB", body)
            elif tag == b"PLTE": plte = body
            elif tag == b"tRNS": trns = body
            elif tag == b"IDAT": idat.append(body)
            elif tag == b"IEND": break
        if depth != 8 or inter: raise ValueError("only 8-bit, non-interlaced PNGs are read")
        ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
        raw = zlib.decompress(b"".join(idat))
        stride = w * ch
        prev = bytearray(stride)
        out = bytearray(w * h * 4)
        p = 0
        for r in range(h):
            f = raw[p]; line = bytearray(raw[p + 1:p + 1 + stride]); p += 1 + stride
            if f == 1:
                for i in range(ch, stride): line[i] = (line[i] + line[i - ch]) & 255
            elif f == 2:
                for i in range(stride): line[i] = (line[i] + prev[i]) & 255
            elif f == 3:
                for i in range(stride): line[i] = (line[i] + ((line[i - ch] if i >= ch else 0) + prev[i]) // 2) & 255
            elif f == 4:
                for i in range(stride):
                    a = line[i - ch] if i >= ch else 0; b = prev[i]; c = prev[i - ch] if i >= ch else 0
                    pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                    line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
            q = r * w * 4
            for x in range(w):
                i = x * ch
                if ctype == 6: px = line[i:i + 4]
                elif ctype == 2: px = bytes(line[i:i + 3]) + b"\xff"
                elif ctype == 0: px = bytes((line[i],) * 3) + b"\xff"
                elif ctype == 4: px = bytes((line[i],) * 3) + bytes((line[i + 1],))
                else:
                    k = line[i]
                    px = plte[k * 3:k * 3 + 3] + bytes((trns[k] if k < len(trns) else 255,))
                out[q + x * 4:q + x * 4 + 4] = px
            prev = line
        return cls(w, h, out)

    def png(self) -> bytes:
        "the picture as an 8-bit RGBA PNG"
        w4 = self.width * 4
        raw = b"".join(b"\x00" + bytes(self.data[r * w4:(r + 1) * w4]) for r in range(self.height))

        def chunk(tag, body):
            return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.width, self.height, 8, 6, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
