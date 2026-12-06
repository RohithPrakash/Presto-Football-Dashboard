"""
Team badge cache for football_scores.py.

football-data.org serves team crests as 200x200 PNGs, and Presto's pngdec can
only scale images *up* - so a badge has to be shrunk before it can be drawn at
the ~36px this dashboard wants.

This module downloads a badge once, decodes it in Python, box-filters it down
to the target size, flattens it onto the panel colour, and re-encodes it as a
small PNG held in memory. pngdec then draws it from RAM at native size, which
is fast.

Nothing is written to the filesystem, deliberately. Presto's display driver
runs a render loop on core1, and a flash write has to lock that core out while
XIP is halted - a path the driver itself marks "not tight but endless
potentially". On hardware it deadlocks the board: the screen freezes and USB
stops responding. Pimoroni's own launcher sidesteps this by keeping its
scratch files on a PSRAM ramfs rather than flash.

Crest URLs arrive with the match data and are served from a plain CDN that
needs no token and counts against no quota, so re-fetching them after a reboot
costs nothing.
"""

import gc
import io
from array import array

import requests

try:
    import micropython
except ImportError:
    # Desktop tests: run the same kernels as plain Python. On the board the
    # compiler reads @micropython.viper itself; it is not a runtime attribute.
    class micropython:
        @staticmethod
        def viper(f):
            return f

    def ptr8(buf):
        return buf

    def ptr32(buf):
        return buf

# PNG colour types.
_GREY = 0
_RGB = 2
_PALETTE = 3
_GREY_ALPHA = 4
_RGBA = 6

_CHANNELS = {_GREY: 1, _RGB: 3, _PALETTE: 1, _GREY_ALPHA: 2, _RGBA: 4}

_CRC_TABLE = []


def _crc_table():
    if not _CRC_TABLE:
        for n in range(256):
            c = n
            for _ in range(8):
                c = (0xEDB88320 ^ (c >> 1)) if (c & 1) else (c >> 1)
            _CRC_TABLE.append(c)
    return _CRC_TABLE


def _crc32(data, crc=0):
    table = _crc_table()
    crc ^= 0xFFFFFFFF
    for byte in data:
        crc = table[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def _adler32(data):
    a, b = 1, 0
    for byte in data:
        a = (a + byte) % 65521
        b = (b + a) % 65521
    return (b << 16) | a


def _inflate_stream(data):
    """A file-like reader over zlib-compressed data, streaming if we can."""
    try:
        import deflate
        return deflate.DeflateIO(io.BytesIO(data), deflate.ZLIB)
    except (ImportError, AttributeError):
        import zlib
        return io.BytesIO(zlib.decompress(data))


def _read_exact(stream, count):
    """Read exactly `count` bytes, or fewer only at genuine end of stream.

    A decompressing stream is free to hand back short reads, so asking once is
    not enough.
    """
    chunks = bytearray()
    while len(chunks) < count:
        part = stream.read(count - len(chunks))
        if not part:
            break
        chunks += part
    return chunks


@micropython.viper
def _unfilter_kernel(line, prev, bpp: int, ftype: int):
    cur = ptr8(line)
    p = ptr8(prev)
    n = int(len(line))
    if ftype == 1:
        for i in range(bpp, n):
            cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
    elif ftype == 2:
        for i in range(n):
            cur[i] = (cur[i] + p[i]) & 0xFF
    elif ftype == 3:
        for i in range(n):
            left = 0
            if i >= bpp:
                left = cur[i - bpp]
            cur[i] = (cur[i] + ((left + p[i]) >> 1)) & 0xFF
    elif ftype == 4:
        for i in range(n):
            a = 0
            c = 0
            if i >= bpp:
                a = cur[i - bpp]
                c = p[i - bpp]
            b = p[i]
            pp = a + b - c
            pa = pp - a
            if pa < 0:
                pa = 0 - pa
            pb = pp - b
            if pb < 0:
                pb = 0 - pb
            pc = pp - c
            if pc < 0:
                pc = 0 - pc
            if pa <= pb and pa <= pc:
                cur[i] = (cur[i] + a) & 0xFF
            elif pb <= pc:
                cur[i] = (cur[i] + b) & 0xFF
            else:
                cur[i] = (cur[i] + c) & 0xFF


def _unfilter(line, prev, bpp, ftype):
    """Reverse a PNG scanline filter, in place."""
    if ftype > 4:
        raise ValueError("bad PNG filter {}".format(ftype))
    _unfilter_kernel(line, prev, bpp, ftype)


@micropython.viper
def _expand_row(line, rgba, table, params) -> int:
    """One scanline to RGBA8. Returns 1 on an out-of-range palette index.

    params: [colour type, bytes per channel, width, palette entries].
    Viper takes at most four arguments, hence the packed params.
    """
    src = ptr8(line)
    out = ptr8(rgba)
    pal = ptr8(table)
    prm = ptr32(params)
    ctype = int(prm[0])
    bpc = int(prm[1])
    width = int(prm[2])
    entries = int(prm[3])
    if ctype == 3:
        for x in range(width):
            idx = int(src[x])
            if idx >= entries:
                return 1
            o = x * 4
            q = idx * 4
            out[o] = pal[q]
            out[o + 1] = pal[q + 1]
            out[o + 2] = pal[q + 2]
            out[o + 3] = pal[q + 3]
        return 0
    channels = 1
    if ctype == 6:
        channels = 4
    elif ctype == 2:
        channels = 3
    elif ctype == 4:
        channels = 2
    sample = channels * bpc
    for x in range(width):
        i = x * sample
        o = x * 4
        if ctype == 6 or ctype == 2:
            out[o] = src[i]
            out[o + 1] = src[i + bpc]
            out[o + 2] = src[i + 2 * bpc]
            if ctype == 6:
                out[o + 3] = src[i + 3 * bpc]
            else:
                out[o + 3] = 255
        else:
            g = src[i]
            out[o] = g
            out[o + 1] = g
            out[o + 2] = g
            if ctype == 4:
                out[o + 3] = src[i + bpc]
            else:
                out[o + 3] = 255
    return 0


@micropython.viper
def _accumulate_row(rgba, acc, params):
    """Add one RGBA8 scanline into the box filter cells.

    acc holds five ints per cell: premultiplied r, g, b, alpha, pixel count.
    params: [width, output width, first cell of this output row].
    """
    src = ptr8(rgba)
    cells = ptr32(acc)
    prm = ptr32(params)
    width = int(prm[0])
    out_w = int(prm[1])
    base = int(prm[2])
    for x in range(width):
        o = x * 4
        a = int(src[o + 3])
        c = (base + (x * out_w) // width) * 5
        cells[c] = int(cells[c]) + int(src[o]) * a
        cells[c + 1] = int(cells[c + 1]) + int(src[o + 1]) * a
        cells[c + 2] = int(cells[c + 2]) + int(src[o + 2]) * a
        cells[c + 3] = int(cells[c + 3]) + a
        cells[c + 4] = int(cells[c + 4]) + 1


def _read_chunks(data):
    """Yield (type, payload) for each PNG chunk."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos = 8
    end = len(data)
    while pos + 8 <= end:
        length = int.from_bytes(data[pos:pos + 4], "big")
        kind = bytes(data[pos + 4:pos + 8])
        payload = data[pos + 8:pos + 8 + length]
        yield kind, payload
        pos += 12 + length          # length + type + data + crc


def _saturation(r, g, b):
    high = max(r, g, b)
    if high == 0:
        return 0.0
    return (high - min(r, g, b)) / float(high)


def _pick_palette(buckets, count):
    """Choose a few colours that read as "the club's colours".

    A crest is mostly outline and white space, so the commonest colour is
    rarely the interesting one. Weighting by saturation pushes the accent
    colour to the front while still letting a genuinely dominant black or
    white through.
    """
    entries = []
    for total, r_sum, g_sum, b_sum in buckets.values():
        r = r_sum // total
        g = g_sum // total
        b = b_sum // total
        # Ignore the near-white paper a lot of crests sit on.
        if r > 235 and g > 235 and b > 235:
            continue
        entries.append([total, r, g, b])
    if not entries:
        return []

    # Merge neighbouring buckets first. Shading and anti-aliasing spread one
    # ink across several buckets, so scoring them separately would let a
    # tightly grouped minor colour beat the club's actual primary.
    entries.sort(key=lambda e: e[0], reverse=True)
    clusters = []
    for total, r, g, b in entries:
        for cluster in clusters:
            cr = cluster[1] // cluster[0]
            cg = cluster[2] // cluster[0]
            cb = cluster[3] // cluster[0]
            if abs(r - cr) + abs(g - cg) + abs(b - cb) < 110:
                cluster[0] += total
                cluster[1] += r * total
                cluster[2] += g * total
                cluster[3] += b * total
                break
        else:
            clusters.append([total, r * total, g * total, b * total])

    scored = []
    for total, r_sum, g_sum, b_sum in clusters:
        r = r_sum // total
        g = g_sum // total
        b = b_sum // total
        scored.append((total * (1.0 + 1.5 * _saturation(r, g, b)), r, g, b))
    scored.sort(key=lambda item: item[0], reverse=True)

    return [(r, g, b) for _score, r, g, b in scored[:count]]


def decode_scaled(data, box, background, palette_size=3):
    """Decode a PNG and box-filter it down to fit `box`, over `background`.

    Returns (width, height, RGB bytes, palette), where palette is a list of
    up to `palette_size` (r, g, b) tuples describing the club's colours -
    used to drive the LEDs. Raises ValueError on anything it cannot read.
    """
    width = height = 0
    depth = colour_type = interlace = 0
    palette = None
    trns = None
    idat = bytearray()

    for kind, payload in _read_chunks(data):
        if kind == b"IHDR":
            width = int.from_bytes(payload[0:4], "big")
            height = int.from_bytes(payload[4:8], "big")
            depth = payload[8]
            colour_type = payload[9]
            interlace = payload[12]
        elif kind == b"PLTE":
            palette = payload
        elif kind == b"tRNS":
            trns = payload
        elif kind == b"IDAT":
            idat += payload
        elif kind == b"IEND":
            break

    # Badges come through as 8-bit almost always, but 16-bit RGBA does turn up.
    # Sub-byte depths (1/2/4) are rare enough to not be worth unpacking; the
    # caller falls back to drawing initials when we refuse one.
    if depth not in (8, 16):
        raise ValueError("unsupported bit depth {}".format(depth))
    if interlace:
        raise ValueError("interlaced PNGs not supported")
    if colour_type not in _CHANNELS:
        raise ValueError("unsupported colour type {}".format(colour_type))
    if colour_type == _PALETTE and palette is None:
        raise ValueError("palette PNG without a PLTE chunk")
    if not width or not height:
        raise ValueError("bad PNG size")

    channels = _CHANNELS[colour_type]
    # Bytes per channel. For 16-bit we read only the high byte of each sample,
    # which is the usual way to reduce 16-bit to 8-bit.
    bpc = depth // 8
    sample = channels * bpc
    stride = width * sample

    # Preserve the aspect ratio - badges are not all square.
    scale = min(box / width, box / height)
    out_w = max(1, min(box, int(width * scale + 0.5)))
    out_h = max(1, min(box, int(height * scale + 0.5)))

    # Box filter accumulators, five per cell (see _accumulate_row), plus how
    # many source pixels landed in each cell (the mapping does not divide evenly).
    cells = out_w * out_h
    acc = array("i", [0] * (cells * 5))

    # Palette as RGBA, so the kernel never has to look at PLTE/tRNS itself.
    table = bytearray(4)
    entries = 0
    if colour_type == _PALETTE:
        entries = len(palette) // 3
        table = bytearray(entries * 4)
        for idx in range(entries):
            table[idx * 4:idx * 4 + 3] = palette[idx * 3:idx * 3 + 3]
            table[idx * 4 + 3] = trns[idx] if trns is not None and idx < len(trns) else 255
    expand = array("i", (colour_type, bpc, width, entries))
    accumulate = array("i", (width, out_w, 0))

    # Colour histogram for the LEDs, gathered from the opaque source pixels
    # as we go: a crest is decoded once, so this costs nothing extra beyond
    # the counting itself. Keyed by RGB quantised to 4 bits per channel,
    # holding [count, r total, g total, b total].
    buckets = {}
    sample_step = 1 + max(width, height) // 120   # ~100x100 samples at most

    stream = _inflate_stream(bytes(idat))
    prev = bytearray(stride)
    line = bytearray(stride)
    rgba = bytearray(width * 4)

    for y in range(height):
        ftype = _read_exact(stream, 1)
        if not ftype:
            raise ValueError("PNG data ended early")
        chunk = _read_exact(stream, stride)
        if len(chunk) != stride:
            raise ValueError("PNG scanline short")
        line[:] = chunk
        _unfilter(line, prev, sample, ftype[0])
        if _expand_row(line, rgba, table, expand):
            raise ValueError("palette index out of range")

        accumulate[2] = ((y * out_h) // height) * out_w
        _accumulate_row(rgba, acc, accumulate)

        # Only solid pixels say anything about the club's colours.
        if y % sample_step == 0:
            for o in range(0, width * 4, sample_step * 4):
                if rgba[o + 3] > 200:
                    r, g, b = rgba[o], rgba[o + 1], rgba[o + 2]
                    key = ((r >> 4) << 8) | ((g >> 4) << 4) | (b >> 4)
                    bucket = buckets.get(key)
                    if bucket is None:
                        buckets[key] = [1, r, g, b]
                    else:
                        bucket[0] += 1
                        bucket[1] += r
                        bucket[2] += g
                        bucket[3] += b

        prev, line = line, prev

    bg_r, bg_g, bg_b = background
    out = bytearray(cells * 3)
    for cell in range(cells):
        c = cell * 5
        alpha = acc[c + 3]
        o = cell * 3
        if alpha == 0:
            out[o] = bg_r
            out[o + 1] = bg_g
            out[o + 2] = bg_b
            continue
        # Un-premultiply to get the cell's colour, then blend it over the
        # background by its average coverage.
        r = acc[c] // alpha
        g = acc[c + 1] // alpha
        b = acc[c + 2] // alpha
        cover = alpha / float(acc[c + 4] * 255)
        out[o] = int(r * cover + bg_r * (1.0 - cover) + 0.5)
        out[o + 1] = int(g * cover + bg_g * (1.0 - cover) + 0.5)
        out[o + 2] = int(b * cover + bg_b * (1.0 - cover) + 0.5)

    return out_w, out_h, bytes(out), _pick_palette(buckets, palette_size)


def _chunk(kind, payload):
    return (len(payload).to_bytes(4, "big") + kind + payload
            + _crc32(kind + payload).to_bytes(4, "big"))


def encode_png(width, height, rgb):
    """Write an 8-bit RGB PNG using uncompressed deflate blocks."""
    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)                                # filter: none
        raw += rgb[y * stride:(y + 1) * stride]

    body = bytearray(b"\x78\x01")                    # zlib header, no compression
    pos = 0
    total = len(raw)
    while True:
        block = raw[pos:pos + 65535]
        pos += len(block)
        final = 1 if pos >= total else 0
        body.append(final)
        body += len(block).to_bytes(2, "little")
        body += (len(block) ^ 0xFFFF).to_bytes(2, "little")
        body += block
        if final:
            break
    body += _adler32(raw).to_bytes(4, "big")

    ihdr = (width.to_bytes(4, "big") + height.to_bytes(4, "big")
            + bytes((8, 2, 0, 0, 0)))                # 8-bit, truecolour
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", bytes(body)) + _chunk(b"IEND", b""))


def _quiet(*_args):
    pass


class BadgeCache:
    """Downloads, shrinks and keeps team badges in memory.

    Badges are held as ready-to-draw PNG bytes rather than files - see the
    module docstring for why the filesystem is off limits while the display is
    running. `limit` bounds how many are kept, since a season brings a lot of
    opponents through; the least recently requested are dropped first.
    """

    def __init__(self, size, background, log=None, limit=24):
        self.size = size
        self.background = background
        self.log = log or _quiet
        self.limit = limit
        self.ready = {}          # team id -> (width, height, PNG bytes)
        self.palettes = {}       # team id -> [(r, g, b), ...] for the LEDs
        self.order = []          # team ids, least recently used first
        self.failed = set()
        self.pending = []

    def buffer(self, team_id):
        """The badge's PNG bytes, ready for pngdec's open_RAM, or None."""
        entry = self.ready.get(team_id)
        if entry is None:
            return None
        # Touch it so it survives trimming.
        if team_id in self.order:
            self.order.remove(team_id)
            self.order.append(team_id)
        return entry[2]

    def size_of(self, team_id):
        """The badge's pixel size, for centring it in its box."""
        entry = self.ready.get(team_id)
        return (entry[0], entry[1]) if entry else (self.size, self.size)

    def forget(self, team_id):
        """Drop a badge that would not draw, so we stop trying."""
        self.ready.pop(team_id, None)
        self.palettes.pop(team_id, None)
        if team_id in self.order:
            self.order.remove(team_id)
        self.failed.add(team_id)

    def _trim(self):
        while len(self.order) > self.limit:
            oldest = self.order.pop(0)
            self.ready.pop(oldest, None)
            self.palettes.pop(oldest, None)

    def request(self, wanted):
        """Queue any badges we do not have yet, as (team_id, crest_url)."""
        queued = [t for t, _ in self.pending]
        for team_id, url in wanted:
            if (team_id in self.ready or team_id in self.failed
                    or team_id in queued or not team_id or not url):
                continue
            self.pending.append((team_id, url))
            queued.append(team_id)

    def process_one(self):
        """Fetch and convert a single queued badge. Returns True if it worked.

        Deliberately one at a time so the dashboard keeps redrawing while a
        season's worth of opponents trickles in.
        """
        if not self.pending:
            return False
        team_id, url = self.pending.pop(0)

        response = None
        try:
            response = requests.get(url, timeout=15)
            if response.status_code != 200:
                raise ValueError("HTTP {}".format(response.status_code))
            data = response.content
        except (OSError, ValueError) as e:
            self.log("Badge download failed for", team_id, "-", e)
            self.failed.add(team_id)
            return False
        finally:
            if response is not None:
                response.close()

        try:
            width, height, rgb, palette = decode_scaled(data, self.size, self.background)
            del data
            # bytearray, not bytes: pngdec takes a writable buffer, and it is
            # read just-in-time at decode, so this has to stay referenced.
            blob = bytearray(encode_png(width, height, rgb))
            del rgb
        except (ValueError, MemoryError) as e:
            self.log("Badge conversion failed for", team_id, "-", e)
            self.failed.add(team_id)
            gc.collect()
            return False
        finally:
            # Decoding a 200x200 PNG builds several thousand-element lists and
            # a full-size source buffer. Hand that back now rather than
            # leaving it for whenever the main loop next collects.
            gc.collect()

        self.ready[team_id] = (width, height, blob)
        self.palettes[team_id] = palette
        if team_id in self.order:
            self.order.remove(team_id)
        self.order.append(team_id)
        self._trim()
        self.log("Badge ready:", team_id, "{}x{}".format(width, height), palette)
        return True

    def colours(self, team_id):
        """The club's colours, most distinctive first. Empty until converted."""
        return self.palettes.get(team_id, [])
