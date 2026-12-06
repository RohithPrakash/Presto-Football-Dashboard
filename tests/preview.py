"""Render draw_screen() to SVG so the 480x480 layout can be eyeballed."""
import os
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
import datetime
import sys
import types

SRC = os.path.join(REPO, "device", "football_scores.py")

import struct

ops = []          # drawing operations, in order
cur = {"pen": (0, 0, 0), "size": 24, "font": "Roboto-Medium.af"}


def load_af(name):
    """Glyph advances and outlines from the .af files the board loads.

    Layout per tools/af2.py: header, 8-byte glyph entries, contour point
    counts, then s8 points. Alright Fonts draws a glyph unit at size/128 px.
    """
    data = open(os.path.join(REPO, "device", name), "rb").read()
    _flags, count, _contours, _points = struct.unpack(">HHHH", data[4:12])
    entries, off = [], 12
    for _ in range(count):
        cp, _x, _y, _w, _h, adv, n = struct.unpack(">HbbBBBB", data[off:off + 8])
        entries.append((cp, adv, n))
        off += 8
    counts = []
    for _cp, _adv, n in entries:
        counts.append([struct.unpack(">H", data[off + 2 * i:off + 2 * i + 2])[0]
                       for i in range(n)])
        off += 2 * n
    glyphs = {}
    for (cp, adv, _n), cs in zip(entries, counts):
        contours = []
        for c in cs:
            pts = struct.unpack(">%db" % (2 * c), data[off:off + 2 * c])
            contours.append(list(zip(pts[0::2], pts[1::2])))
            off += 2 * c
        glyphs[chr(cp)] = (adv, contours)
    return glyphs


FONTS = {name: load_af(name) for name in ("Roboto-Medium.af", "BarlowCondensed-ExtraBold.af")}

# Measured from the real advances, with 8% to spare for hinting and rounding
# on the board, so a layout that passes here has a little room there.
WIDTH_MARGIN = 1.08


def exact_width(s, size, font="Roboto-Medium.af"):
    glyphs = FONTS[font]
    return sum(glyphs.get(ch, glyphs["?"] if "?" in glyphs else (0, []))[0]
               for ch in s) * size / 128.0


def text_width(s, size, font="Roboto-Medium.af"):
    return exact_width(s, size, font) * WIDTH_MARGIN


class Poly:
    def __init__(self):
        self.shape = None

    def rectangle(self, x, y, w, h, corners=(0, 0, 0, 0), stroke=0):
        self.shape = ("rect", x, y, w, h, corners[0] if corners else 0)

    def circle(self, x, y, r, stroke=0):
        self.shape = ("circle", x, y, r)


class Vec:
    def __init__(self, *a, **k): pass
    def set_antialiasing(self, *a): pass
    def set_transform(self, *a): pass
    def set_font(self, name, size):
        cur["size"] = size
        cur["font"] = name
    def set_font_size(self, size): cur["size"] = size
    def set_font_letter_spacing(self, *a): pass
    def set_font_word_spacing(self, *a): pass
    def set_font_line_height(self, *a): pass
    def set_font_align(self, *a): pass

    def measure_text(self, t, x=0, y=0, angle=None):
        return (0, 0, exact_width(t, cur["size"], cur["font"]), cur["size"])

    def text(self, t, x, y, angle=None, max_width=0, max_height=0):
        missing = [ch for ch in t if ch not in FONTS[cur["font"]]]
        assert not missing, "%s has no glyph for %r in %r" % (cur["font"], missing, t)
        ops.append(("text", t, x, y, cur["size"], cur["pen"], cur["font"]))

    def draw(self, poly):
        ops.append(("shape", poly.shape, cur["pen"]))


class Display:
    def get_bounds(self): return (480, 480)
    def create_pen(self, r, g, b): return (r, g, b)
    def set_pen(self, pen): cur["pen"] = pen
    def clear(self): ops.append(("clear", cur["pen"]))
    def rectangle(self, x, y, w, h): ops.append(("shape", ("rect", x, y, w, h, 0), cur["pen"]))
    def circle(self, x, y, r): ops.append(("shape", ("circle", x, y, r), cur["pen"]))
    def __getattr__(self, n): return lambda *a, **k: None


class Presto:
    def __init__(self, *a, **k): self.display = Display()
    def update(self): pass
    def connect(self): return True
    def __getattr__(self, n): return lambda *a, **k: None


def stub(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m


BADGE_DIR = os.path.join(HERE, "badges")
_have = {int(n.split(".")[0]) for n in __import__("os").listdir(BADGE_DIR)}

# The real badge module, loaded under another name so the stub below (which
# stands in for the on-device cache) does not shadow it.
import importlib.util as _ilu

sys.modules["requests"] = types.ModuleType("requests")
_real_spec = _ilu.spec_from_file_location(
    "_real_badges", os.path.join(REPO, "device", "football_badges.py"))
real_badges = _ilu.module_from_spec(_real_spec)
_real_spec.loader.exec_module(real_badges)


class PNG:
    """Records a badge draw, and carries the real image through to the SVG."""
    def __init__(self, *a, **k): self.tag = None

    def open_RAM(self, buf):
        self.tag = bytes(buf[:24]).decode()   # our stub puts "id:<n>" in front

    def decode(self, x, y, **k):
        ops.append(("badge", self.tag, x, y))


class BadgeCache:
    """Serves the real downloaded badges, shrunk by the real decoder."""
    def __init__(self, size, background, log=None, limit=24):
        self.size = size
        self.background = background
        self.dims = {}
        self._palettes = {}
        self.pending = []

    def buffer(self, team_id):
        if team_id not in _have:
            return None
        return bytearray(("id:%d:%d" % (team_id, self.size)).ljust(24).encode())

    def size_of(self, team_id):
        if team_id not in self.dims:
            real = real_badges
            data = open("%s/%d.png" % (BADGE_DIR, team_id), "rb").read()
            w, h, _rgb, _pal = real.decode_scaled(data, self.size, self.background)
            self.dims[team_id] = (w, h)
        return self.dims[team_id]

    def colours(self, team_id):
        if team_id not in _have:
            return []
        if team_id not in self._palettes:
            data = open("%s/%d.png" % (BADGE_DIR, team_id), "rb").read()
            _w, _h, _rgb, pal = real_badges.decode_scaled(data, self.size, self.background)
            self._palettes[team_id] = pal
        return self._palettes[team_id]
    def forget(self, team_id): pass
    def request(self, ids): pass
    def process_one(self): return False


sys.path.insert(0, os.path.join(REPO, "device"))
stub("pngdec", PNG=PNG)
stub("football_badges", BadgeCache=BadgeCache)
stub("presto", Presto=Presto)
stub("picovector", ANTIALIAS_BEST=0, PicoVector=Vec, Polygon=Poly, Transform=object)
stub("ntptime", settime=lambda: None)
stub("requests", get=lambda *a, **k: None)
stub("secrets", FOOTBALL_DATA_TOKEN="tok", FAVOURITE_TEAMS=[65], UTC_OFFSET=1,
     USE_24_HOUR=True, WIFI_SSID="", WIFI_PASSWORD="")

src = open(SRC, encoding="utf-8").read().split("# --- Startup ---")[0]
fs = types.ModuleType("fs")
exec(compile(src, SRC, "exec"), fs.__dict__)

# --- scene setup -------------------------------------------------------------
NOW = int(datetime.datetime(2026, 9, 21, 12, 0, tzinfo=datetime.timezone.utc).timestamp())
fs.now_unix = lambda: NOW
fs.save_state = lambda: None
fs.tz_offset = 3600
fs.state["limit"], fs.state["used"] = 100, 13


# football-data.org team ids, matching the crests fetch_badges.py downloads.
TEAMS = {"Man City": 65, "Arsenal": 57, "Chelsea": 61, "Liverpool": 64,
         "Man United": 66, "Newcastle": 67, "Tottenham": 73,
         "Dortmund": 4, "Bayern": 5, "Real Madrid": 86, "Inter": 108,
         "PSG": 524, "Gladbach": 18, "Juventus": 109, "Sporting CP": 498, "Porto": 503}
FAV = TEAMS["Man City"]


def fx(fid, days, hour, home, away, league, status="TIMED", gh=None, ga=None, elapsed=None,
       fav=None, minute=0):
    ts = NOW + days * 86400
    ts = ts - (ts % 86400) + hour * 3600 + minute * 60 - 3600   # local time -> utc
    c = fs.civil_from_unix(ts + 3600)
    return {"id": fid, "ts": ts,
            "date": "%04d-%02d-%02dT%02d:%02d:00+01:00" % (c[0], c[1], c[2], c[3], c[4]),
            "status": status, "elapsed": elapsed, "league": league,
            "home": home, "home_id": TEAMS[home],
            "away": away, "away_id": TEAMS[away],
            "gh": gh, "ga": ga, "fav": fav or FAV, "finished_at": None}


UPCOMING = [
    fx(2, 6, 15, "Man City", "Man United", "Premier League"),
    fx(3, 9, 20, "Dortmund", "Man City", "UEFA Champions League"),
    fx(4, 13, 12, "Man City", "Chelsea", "Premier League"),
    fx(5, 17, 17, "Newcastle", "Man City", "Premier League"),
    fx(6, 20, 19, "Man City", "Tottenham", "Premier League"),
]


def scene(name, setup):
    ops.clear()
    fs.schedule.clear()
    fs.live_fixtures.clear()
    fs.state["results"] = {}
    fs.failures.clear()
    fs.badges.pending = []
    fs.FAVOURITE_TEAMS = [FAV]
    fs.USE_24_HOUR = True
    fs.next_schedule_fetch = 0
    fs.detail_seen = True          # the tap hint has its own scene
    setup()
    fs.draw_screen()
    return name, list(ops)


def upcoming_only():
    fs.schedule[FAV] = list(UPCOMING)


def live():
    fs.schedule[FAV] = list(UPCOMING)
    m = fx(1, 0, 12, "Man City", "Liverpool", "Premier League",
           status="IN_PLAY", gh=2, ga=1, elapsed=67)
    m["ts"] = NOW - 4200
    m["gh_ht"], m["ga_ht"] = 1, 1
    fs.live_fixtures[1] = m


def live_stale():
    """Live polls failing: the last score is marked with its age."""
    live()
    fs.live_fixtures[1]["seen"] = NOW - 12 * 60


def finished():
    fs.schedule[FAV] = list(UPCOMING)
    m = fx(1, 0, 12, "Tottenham", "Man City", "Premier League",
           status="FINISHED", gh=1, ga=3, elapsed=90)
    m["gh_ht"], m["ga_ht"] = 0, 2
    m["ts"] = NOW - 9000
    m["finished_at"] = NOW - 1800
    fs.state["results"] = {"1": m}


def half_time():
    fs.schedule[FAV] = list(UPCOMING)
    m = fx(1, 0, 12, "Man City", "PSG", "UEFA Champions League",
           status="PAUSED", gh=0, ga=0, elapsed=45)
    m["ts"] = NOW - 3000
    fs.live_fixtures[1] = m


def badges_loading():
    """First run: badges have not downloaded yet, so initials stand in."""
    rows = []
    for i, src in enumerate(UPCOMING[:5]):
        row = dict(src)
        # Point the opponent at an id with no cached badge.
        if row["home_id"] == FAV:
            row["away_id"] = 900000 + i
        else:
            row["home_id"] = 900000 + i
        rows.append(row)
    fs.schedule[FAV] = rows
    fs.badges.pending = [(900000 + i, "") for i in range(5)]


def upcoming_tonight():
    """Kick off later today: the ticket leads with the time."""
    tonight = fx(7, 0, 20, "Arsenal", "Man City", "Premier League")
    fs.schedule[FAV] = [tonight] + list(UPCOMING[:4])


def no_fixtures():
    """Nothing scheduled: names the club and when it looks again."""
    fs.FAVOURITE_TEAMS = ["Manchester City"]
    fs.schedule[FAV] = []
    fs.next_schedule_fetch = NOW + 6 * 3600


def first_boot_hint():
    """No match opened since boot: the header says matches can be tapped."""
    fs.schedule[FAV] = list(UPCOMING)
    fs.detail_seen = False


DORTMUND, ARSENAL, SPORTING = TEAMS["Dortmund"], TEAMS["Arsenal"], TEAMS["Sporting CP"]


def two_clubs():
    """Following City and Dortmund: every row says whose match it is."""
    fs.FAVOURITE_TEAMS = [FAV, DORTMUND]
    fs.schedule[FAV] = [UPCOMING[0], UPCOMING[2], UPCOMING[4]]
    fs.schedule[DORTMUND] = [
        fx(20, 7, 18, "Dortmund", "Bayern", "Bundesliga", fav=DORTMUND),
        fx(21, 9, 20, "Dortmund", "Man City", "UEFA Champions League", fav=DORTMUND),
        fx(22, 14, 15, "Juventus", "Dortmund", "UEFA Champions League", fav=DORTMUND)]


def yellow_live():
    """A yellow crest: the dark-ink path, on a live score."""
    fs.FAVOURITE_TEAMS = [DORTMUND]
    fs.schedule[DORTMUND] = [
        fx(30, 6, 15, "Bayern", "Dortmund", "Bundesliga", fav=DORTMUND),
        fx(31, 9, 20, "Dortmund", "Man City", "UEFA Champions League", fav=DORTMUND),
        fx(32, 13, 15, "Dortmund", "Gladbach", "Bundesliga", fav=DORTMUND)]
    m = fx(1, 0, 12, "Dortmund", "Real Madrid", "UEFA Champions League",
           status="IN_PLAY", gh=3, ga=2, elapsed=88, fav=DORTMUND)
    m["ts"] = NOW - 5600
    m["gh_ht"], m["ga_ht"] = 1, 2
    fs.live_fixtures[1] = m


def red_twelve_hour():
    """A red crest on a 12-hour clock: "7:45 PM" has to fit the countdown."""
    fs.FAVOURITE_TEAMS = [ARSENAL]
    fs.USE_24_HOUR = False
    fs.schedule[ARSENAL] = [
        fx(40, 0, 19, "Tottenham", "Arsenal", "Premier League", fav=ARSENAL, minute=45),
        fx(41, 4, 22, "Arsenal", "Inter", "UEFA Champions League", fav=ARSENAL),
        fx(42, 8, 12, "Arsenal", "Chelsea", "Premier League", fav=ARSENAL, minute=30),
        fx(43, 12, 17, "Liverpool", "Arsenal", "Premier League", fav=ARSENAL, minute=30),
        fx(44, 16, 20, "Arsenal", "Juventus", "UEFA Champions League", fav=ARSENAL)]


def green_finished():
    """A green crest: a held result in another club's colours."""
    fs.FAVOURITE_TEAMS = [SPORTING]
    fs.schedule[SPORTING] = [
        fx(50, 3, 20, "Sporting CP", "Juventus", "UEFA Champions League", fav=SPORTING),
        fx(51, 6, 18, "Porto", "Sporting CP", "Primeira Liga", fav=SPORTING, minute=30),
        fx(52, 10, 20, "PSG", "Sporting CP", "UEFA Champions League", fav=SPORTING),
        fx(53, 13, 17, "Sporting CP", "Inter", "UEFA Champions League", fav=SPORTING)]
    m = fx(1, 0, 12, "Sporting CP", "Porto", "Primeira Liga",
           status="FINISHED", gh=2, ga=1, elapsed=90, fav=SPORTING)
    m["gh_ht"], m["ga_ht"] = 1, 1
    m["ts"] = NOW - 9000
    m["finished_at"] = NOW - 1800
    fs.state["results"] = {"1": m}


def big_score():
    """Two-digit score, a long name to trim and a black crest that needs its ring."""
    fs.schedule[FAV] = list(UPCOMING)
    m = fx(1, 0, 12, "Man City", "Gladbach", "UEFA Champions League",
           status="FINISHED", gh=10, ga=1)
    m["away"] = "Borussia Monchengladbach"
    m["gh_ht"], m["ga_ht"] = 6, 0
    m["ts"] = NOW - 9000
    m["finished_at"] = NOW - 1800
    fs.state["results"] = {"1": m}


def fetch_error():
    """A failed refresh: the cached fixtures stay, the header says why."""
    fs.schedule[FAV] = list(UPCOMING)
    fs.failures[FAV] = fs.OFFLINE
    fs.fresh_at = NOW - 95 * 60


content_heights = {}


def detail_scene(name, setup):
    """Render a detail view rather than the dashboard."""
    ops.clear()
    fs.schedule.clear()
    fs.live_fixtures.clear()
    fs.state["results"] = {}
    fs.failures.clear()
    fs.detail_scroll = 0
    fs.detail_h2h.clear()
    fs.view = "detail"
    fs.detail_fixture = setup()
    content_heights[name] = fs.draw_detail()
    fs.view = "dashboard"
    return name, list(ops)


H2H = [
    {"when": "8 Feb 26", "home": "LIV", "away": "MCI", "home_id": TEAMS["Liverpool"],
     "gh": 1, "ga": 2, "winner": "AWAY"},
    {"when": "9 Nov 25", "home": "MCI", "away": "LIV", "home_id": TEAMS["Man City"],
     "gh": 3, "ga": 0, "winner": "HOME"},
    {"when": "23 Feb 25", "home": "MCI", "away": "LIV", "home_id": TEAMS["Man City"],
     "gh": 0, "ga": 2, "winner": "AWAY"},
    {"when": "1 Dec 24", "home": "LIV", "away": "MCI", "home_id": TEAMS["Liverpool"],
     "gh": 2, "ga": 0, "winner": "HOME"},
    {"when": "10 Mar 24", "home": "LIV", "away": "MCI", "home_id": TEAMS["Liverpool"],
     "gh": 1, "ga": 1, "winner": "DRAW"},
    {"when": "25 Nov 23", "home": "MCI", "away": "LIV", "home_id": TEAMS["Man City"],
     "gh": 1, "ga": 1, "winner": "DRAW"},
]


def detail_upcoming():
    f = fx(600, 19, 21, "Liverpool", "Man City", "Premier League")
    f["matchday"] = 8
    fs.detail_h2h[600] = H2H
    return f


def detail_played():
    f = fx(601, 0, 18, "Man City", "Newcastle", "Premier League",
           status="FINISHED", gh=5, ga=3)
    f["gh_ht"], f["ga_ht"] = 3, 2
    f["matchday"] = 5
    f["referee"] = "Robert Jones"
    fs.detail_h2h[601] = H2H[:4]
    return f


def detail_goalless():
    f = fx(602, 0, 18, "Man City", "Chelsea", "Premier League",
           status="FINISHED", gh=0, ga=0)
    f["gh_ht"], f["ga_ht"] = 0, 0
    f["matchday"] = 6
    f["referee"] = "Michael Oliver"
    fs.detail_h2h[602] = []
    return f


def detail_live():
    f = fx(603, 0, 18, "Man City", "Dortmund", "UEFA Champions League",
           status="IN_PLAY", gh=2, ga=1, elapsed=67)
    f["gh_ht"], f["ga_ht"] = 1, 1
    f["matchday"] = 2
    f["referee"] = "Clement Turpin"
    fs.detail_h2h[603] = H2H[:3]
    return f


def detail_h2h_failed():
    """Head to head lookup failed: says so rather than "no meetings"."""
    f = detail_upcoming()
    fs.detail_h2h[600] = fs.H2H_FAILED
    return f


def detail_live_offline():
    """Live polls failing: back bar warns, the old score is quietened."""
    f = detail_live()
    f["seen"] = NOW - 12 * 60
    fs.failures["live"] = fs.OFFLINE
    fs.fresh_at = NOW - 12 * 60
    return f


scenes = [scene("Upcoming only", upcoming_only),
          scene("Upcoming tonight", upcoming_tonight),
          scene("Live match", live),
          scene("Half time", half_time),
          scene("Live, score 12 min old", live_stale),
          scene("Finished (held 24h)", finished),
          scene("Badges still loading", badges_loading),
          scene("No fixtures", no_fixtures),
          scene("Fetch error", fetch_error),
          scene("First boot, tap hint", first_boot_hint),
          scene("Two clubs followed", two_clubs),
          scene("Yellow club, live", yellow_live),
          scene("Red club, 12-hour clock", red_twelve_hour),
          scene("Green club, full time", green_finished),
          scene("Two-digit score, long name", big_score),
          detail_scene("Detail: upcoming fixture", detail_upcoming),
          detail_scene("Detail: finished match", detail_played),
          detail_scene("Detail: goalless", detail_goalless),
          detail_scene("Detail: live match", detail_live),
          detail_scene("Detail: head to head failed", detail_h2h_failed),
          detail_scene("Detail: live, offline 12 min", detail_live_offline)]


# --- SVG ---------------------------------------------------------------------
def rgb(pen): return "rgb(%d,%d,%d)" % pen


_badge_uris = {}


def badge_data_uri(team_id, size):
    """Run the real decoder/encoder, so the preview shows what the device draws."""
    if (team_id, size) not in _badge_uris:
        import base64
        real = real_badges
        data = open("%s/%d.png" % (BADGE_DIR, team_id), "rb").read()
        w, h, px, _pal = real.decode_scaled(data, size, fs.PANEL_RGB)
        blob = real.encode_png(w, h, px)
        _badge_uris[(team_id, size)] = ("data:image/png;base64,"
                                        + base64.b64encode(blob).decode())
    return _badge_uris[(team_id, size)]


def glyph_path(t, x, y, size, font):
    """The string as the board's own glyph outlines, so the preview shows real type."""
    glyphs = FONTS[font]
    scale = size / 128.0
    d = []
    pen_x = x
    for ch in t:
        adv, contours = glyphs[ch]
        for contour in contours:
            d.append("M" + "L".join("%.1f %.1f" % (pen_x + px * scale, y + py * scale)
                                    for px, py in contour) + "Z")
        pen_x += adv * scale
    return "".join(d)


def to_svg(op_list):
    header = ('<svg width="480" height="480" viewBox="0 0 480 480" '
              'xmlns="http://www.w3.org/2000/svg" '
              'font-family="Roboto, Arial, sans-serif">')
    out = [header]
    for op in op_list:
        if op[0] == "clear":
            out.append('<rect x="0" y="0" width="480" height="480" fill="%s"/>' % rgb(op[1]))
        elif op[0] == "shape":
            shape, pen = op[1], op[2]
            if shape is None:
                continue
            if shape[0] == "rect":
                _, x, y, w, h, r = shape
                out.append('<rect x="%g" y="%g" width="%g" height="%g" rx="%g" fill="%s"/>'
                           % (x, y, w, h, r, rgb(pen)))
            else:
                _, x, y, r = shape
                out.append('<circle cx="%g" cy="%g" r="%g" fill="%s"/>' % (x, y, r, rgb(pen)))
        elif op[0] == "badge":
            _, tag, x, y = op
            _id, team_id, size = tag.strip().split(":")
            out.append('<image x="%g" y="%g" href="%s"/>'
                       % (x, y, badge_data_uri(int(team_id), int(size))))
        else:
            _, t, x, y, size, pen, font = op
            out.append('<path d="%s" fill="%s" fill-rule="nonzero"/>'
                       % (glyph_path(t, x, y, size, font), rgb(pen)))
    out.append("</svg>")
    return "".join(out)


cards = "".join(
    "<figure><figcaption>%s</figcaption>%s</figure>" % (name, to_svg(o))
    for name, o in scenes
)
html = """<!doctype html><meta charset="utf-8"><title>Presto football layout</title>
<style>
 body{background:#1b1d22;color:#cfd4dd;font:14px system-ui;margin:24px}
 .row{display:flex;gap:24px;flex-wrap:wrap}
 figure{margin:0}
 figcaption{margin-bottom:8px;font-size:13px;color:#8b94a4}
 svg{border-radius:14px;box-shadow:0 6px 24px #0008}
</style>
<div class="row">%s</div>""" % cards

open("layout.html", "w", encoding="utf-8").write(html)
print("wrote layout.html with", len(scenes), "scenes")

# The README's screenshots, one file per scene.
DOCS = {"Upcoming tonight": "upcoming", "Live match": "live",
        "Finished (held 24h)": "finished", "Badges still loading": "loading",
        "Detail: upcoming fixture": "detail-upcoming",
        "Detail: finished match": "detail-played",
        "Detail: live match": "detail-live", "Detail: goalless": "detail-goalless",
        "Red club, 12-hour clock": "club-red", "Yellow club, live": "club-yellow",
        "Green club, full time": "club-green"}
by_name = dict(scenes)
for name, stem in DOCS.items():
    with open(os.path.join(REPO, "docs", stem + ".svg"), "w", encoding="utf-8") as f:
        f.write(to_svg(by_name[name]))
print("wrote", len(DOCS), "SVGs to docs/")
