"""Convert a TTF/OTF to the Alright Fonts layout picovector on the Presto loads.

Layout, inferred from the board's Roboto-Medium.af (its sizes add up exactly):
  "af!?", u16 flags=1, u16 glyph count, u16 total contours, u16 total points
  per glyph: u16 codepoint, s8 x, s8 y, u8 w, u8 h, u8 advance, u8 contours
  per contour: u16 point count
  points: s8 x, s8 y   (y grows downwards, baseline at 0, contours closed)
Scale matches Roboto-Medium.af: 126 units across ascender to descender.

usage: uv run --no-project --with freetype-py python tools/af2.py font.ttf out.af "characters" [--tabular]

--tabular centres every digit in the widest digit's advance, so a ticking
countdown does not shift sideways (af2.py ignores OpenType tnum features).

BarlowCondensed-ExtraBold.af from github.com/jpt/barlow (OFL 1.1, see docs/LICENSE-Barlow.txt):
  tools/af2.py BarlowCondensed-ExtraBold.ttf BarlowCondensed-ExtraBold.af "0123456789 :-'+.ABCDEFGHIJKLMNOPQRSTUVWXYZ" --tabular
"""
import struct
import sys

import freetype

STEPS = 6   # line segments per curve


def bezier(pts, t):
    while len(pts) > 1:
        pts = [(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t) for a, b in zip(pts, pts[1:])]
    return pts[0]


def glyph(face, cp, scale):
    if face.get_char_index(cp) == 0:
        return None
    face.load_char(cp, freetype.FT_LOAD_NO_SCALE | freetype.FT_LOAD_NO_HINTING)
    outline = face.glyph.outline
    contours = []
    state = {"cur": None}

    def pt(p):
        return (p.x, p.y)

    def move_to(p, _):
        contours.append([pt(p)])
        state["cur"] = pt(p)

    def line_to(p, _):
        contours[-1].append(pt(p))
        state["cur"] = pt(p)

    def curve(ctrl, end):
        start = state["cur"]
        for i in range(1, STEPS + 1):
            contours[-1].append(bezier([start] + ctrl + [end], i / STEPS))
        state["cur"] = end

    def conic_to(c, p, _):
        curve([pt(c)], pt(p))

    def cubic_to(c1, c2, p, _):
        curve([pt(c1), pt(c2)], pt(p))

    outline.decompose(None, move_to=move_to, line_to=line_to, conic_to=conic_to, cubic_to=cubic_to)
    packed = []
    for c in contours:
        c = [(round(x * scale), round(-y * scale)) for x, y in c]
        if c[0] != c[-1]:
            c.append(c[0])
        dedup = [c[0]] + [p for i, p in enumerate(c[1:]) if p != c[i]]
        assert all(-128 <= v <= 127 for p in dedup for v in p), (chr(cp), "outside int8")
        packed.append(dedup)
    bb = outline.get_bbox()
    adv = face.glyph.metrics.horiAdvance
    return (cp, round(bb.xMin * scale), round(bb.yMin * scale), round((bb.xMax - bb.xMin) * scale),
            round((bb.yMax - bb.yMin) * scale), round(adv * scale), packed)


def tabular(glyphs):
    width = max(g[5] for g in glyphs if chr(g[0]).isdigit())
    result = []
    for cp, x, y, w, h, adv, cs in glyphs:
        if chr(cp).isdigit():
            shift = (width - adv) // 2
            cs = [[(px + shift, py) for px, py in c] for c in cs]
            x, adv = x + shift, width
        result.append((cp, x, y, w, h, adv, cs))
    return result


def main(src, out, chars, *flags):
    face = freetype.Face(src)
    scale = 126 / (face.ascender - face.descender)
    glyphs = [g for g in (glyph(face, cp, scale) for cp in sorted({ord(c) for c in chars})) if g]
    if "--tabular" in flags:
        glyphs = tabular(glyphs)
    contours = [c for g in glyphs for c in g[6]]
    points = [p for c in contours for p in c]
    assert len(contours) < 65536 and len(points) < 65536
    data = b"af!?" + struct.pack(">HHHH", 1, len(glyphs), len(contours), len(points))
    for cp, x, y, w, h, adv, cs in glyphs:
        assert 0 <= w < 256 and 0 <= h < 256 and 0 <= adv < 256 and len(cs) < 256
        data += struct.pack(">HbbBBBB", cp, x, y, w, h, adv, len(cs))
    for c in contours:
        data += struct.pack(">H", len(c))
    for x, y in points:
        data += struct.pack(">bb", x, y)
    with open(out, "wb") as f:
        f.write(data)
    print(out, len(glyphs), "glyphs", len(contours), "contours", len(points), "points", len(data), "bytes")


if __name__ == "__main__":
    main(*sys.argv[1:])
