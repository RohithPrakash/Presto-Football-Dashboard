# ICON monitoring
# NAME Football
# DESC Live scores and upcoming fixtures for your favourite teams.

"""
A football dashboard for the Pimoroni Presto.

Shows the next five matches for your favourite team(s) across every
competition they play in. When a match kicks off the panel switches to a live
score, and the final score stays on screen for 24 hours afterwards alongside
the next four fixtures.

Data comes from football-data.org, whose free tier covers the current season
for twelve competitions: the Premier League, La Liga, Serie A, Bundesliga,
Ligue 1, Eredivisie, Primeira Liga, Championship, Brazilian Serie A, the
Champions League, the Euros and the World Cup.

Setup
-----
You will need "Roboto-Medium.af", "BarlowCondensed-ExtraBold.af" and "football_badges.py"
saved to your Presto alongside this script.

Get a free token at https://www.football-data.org/client/register, then add
the following to your secrets.py:

    WIFI_SSID = "your_ssid"
    WIFI_PASSWORD = "your_password"

    FOOTBALL_DATA_TOKEN = "your-token"

    # Team ids, or names which are looked up once per run. Names cost a call
    # or two at startup; ids are free. Find ids in the API's competition
    # listings, e.g. /v4/competitions/PL/teams.
    FAVOURITE_TEAMS = ["Manchester City"]

    # Hours ahead of UTC.
    UTC_OFFSET = 5.5

Call pacing
-----------
The free tier limits requests per minute (10) rather than per day, so the job
is spacing calls out rather than rationing a daily allowance:

* Fixture lists are refreshed every SCHEDULE_REFRESH_S (6h by default), one
  call per team. That same call also carries any recently finished match, so
  holding a final score on screen costs nothing extra.
* While a match is on, only the teams actually playing are polled, at most
  once a minute each.
* api_get refuses to fire if REQUESTS_PER_MINUTE calls have already gone out
  in the last minute, so the limit cannot be tripped even if something loops.
* A failed refresh backs off for SCHEDULE_RETRY_S instead of retrying hard.

Nothing is fetched while there is no match in progress; the countdown and
clock are drawn locally.

Ambient LEDs
------------
The seven LEDs around the screen follow the football. While a match is on the
home side's colour lights the left, the away side's the right, and the top
centre blends them. Afterwards the winner's colour takes the whole ring for
as long as the result is held - a draw keeps the two-sided split. With no
football on, the favourite clubs' colours cycle, one every fifteen minutes.

Colours are sampled from the crests as they are decoded, so nothing extra is
downloaded for them. Every change fades down, swaps, and fades back up.
Set LEDS_ENABLED = False in secrets.py to leave them alone.

Badges
------
Crest URLs come with the match data and are served from a token-free CDN that
counts against no quota. They arrive as 200x200 PNGs and pngdec can only scale
images up, so football_badges.py shrinks each one to BADGE_SIZE and keeps it
in memory. Until a badge is ready the team's initials are drawn in its place,
and badges are fetched one per pass of the main loop so the dashboard stays
responsive on the first run.

Nothing is written to flash
---------------------------
Presto drives the display from a render loop on core1. A flash write has to
lock that core out while XIP is halted, and on hardware that deadlocks the
board - the screen freezes and USB stops responding. So this script keeps all
of its state in RAM and re-derives it at startup instead. The only cost is one
call per team per boot to re-read recent results, plus one per named team to
look up its id: put numeric ids in FAVOURITE_TEAMS to avoid the latter.
"""

import gc
import time

import ntptime
import pngdec
import requests
from football_badges import BadgeCache
from picovector import ANTIALIAS_BEST, PicoVector, Polygon, Transform
from presto import Presto

# --- Configuration ----------------------------------------------------------

try:
    from secrets import FAVOURITE_TEAMS
except ImportError:
    FAVOURITE_TEAMS = []

try:
    from secrets import FOOTBALL_DATA_TOKEN
except ImportError:
    FOOTBALL_DATA_TOKEN = ""

# Hours ahead of UTC, e.g. 5.5 for Kolkata, -5 for New York.
# football-data.org only ever reports UTC.
try:
    from secrets import UTC_OFFSET
except ImportError:
    UTC_OFFSET = 0

try:
    from secrets import USE_24_HOUR
except ImportError:
    USE_24_HOUR = True

try:
    from secrets import LEDS_ENABLED
except ImportError:
    LEDS_ENABLED = True

try:
    from secrets import LED_BRIGHTNESS
except ImportError:
    LED_BRIGHTNESS = 1.0

API_HOST = "https://api.football-data.org/v4"

# The free tier allows 10 requests a minute. There is no daily cap, so the
# budget is about spacing calls out rather than rationing a daily allowance.
REQUESTS_PER_MINUTE = 10

# Never fire two calls closer together than this, whatever else is going on.
MIN_CALL_GAP_S = 7

# How far ahead to ask for fixtures. One call per team covers the recent past
# (for a final score to hold) and the next few months of upcoming matches.
FIXTURE_WINDOW_DAYS = 120
FIXTURE_LOOKBACK_DAYS = 2

# How often to re-read each team's fixture list (seconds). One call per team.
SCHEDULE_REFRESH_S = 6 * 60 * 60

# How long to wait before trying again after a failed fixture refresh, so a
# network or API problem cannot retry its way into the rate limit.
SCHEDULE_RETRY_S = 10 * 60

# Start watching a match this long before kick off, and give up this long
# after it, in case the competition never reports a finished status.
PRE_KICKOFF_LEAD_S = 5 * 60
MATCH_MAX_WINDOW_S = 3 * 60 * 60 + 30 * 60

# How long a final score stays on screen after the match ends.
RESULT_HOLD_S = 24 * 60 * 60

# Bounds for the live polling interval, kept comfortably inside the rate
# limit: one call a minute per team while a match is on.
MIN_LIVE_INTERVAL_S = 60
MAX_LIVE_INTERVAL_S = 15 * 60

# After a failed live poll, try again this soon, doubling on each further
# failure up to MAX_LIVE_INTERVAL_S.
LIVE_RETRY_S = 30

# Give up on a stalled request rather than freezing the screen, touch and LEDs.
HTTP_TIMEOUT_S = 15

# Leave this off when the dashboard runs on its own. If a host has the USB
# serial port open but is not reading it, the CDC transmit buffer fills and
# print() blocks forever - which looks exactly like the board having hung.
# Turn it on only while watching the output over a serial connection.
DEBUG = False

# The twelve competitions the free tier covers, big leagues first so a team
# name is usually found in the first call or two.
FREE_COMPETITIONS = ("PL", "PD", "SA", "BL1", "FL1", "CL",
                     "DED", "PPL", "ELC", "BSA", "EC", "WC")

# Match status values, from the football-data.org v4 documentation.
IN_PLAY = ("IN_PLAY", "PAUSED")
FINISHED = ("FINISHED", "AWARDED")
ABANDONED = ("POSTPONED", "SUSPENDED", "CANCELLED")

DAY_NAMES = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# --- Display setup ----------------------------------------------------------

presto = Presto(full_res=True, ambient_light=False)
display = presto.display
WIDTH, HEIGHT = display.get_bounds()

vector = PicoVector(display)
vector.set_antialiasing(ANTIALIAS_BEST)
vector.set_transform(Transform())
# Words in Roboto Medium; numerals and short capitals in Barlow Condensed
# ExtraBold, which carries only the glyphs below (digits tabular, 54/128 em
# each). font() in the drawing code switches between them.
BODY_FONT = "Roboto-Medium.af"
HEAVY_FONT = "BarlowCondensed-ExtraBold.af"
HEAVY_GLYPHS = "0123456789 :-'+.ABCDEFGHIJKLMNOPQRSTUVWXYZ"
vector.set_font(BODY_FONT, 24)
vector.set_font_letter_spacing(100)
vector.set_font_word_spacing(100)

PANEL_RGB = (26, 30, 40)
BACKGROUND_RGB = (12, 14, 20)

BACKGROUND = display.create_pen(*BACKGROUND_RGB)
PANEL = display.create_pen(*PANEL_RGB)
PANEL_EDGE = display.create_pen(44, 50, 64)
# 5.6:1 on PANEL, so secondary text in the fixture strip stays readable.
MUTED = display.create_pen(140, 150, 168)
# MUTED only reaches 4.3:1 on PANEL_EDGE; placeholder initials get 5.4:1.
INITIALS = display.create_pen(160, 168, 186)
LIVE_RED = display.create_pen(240, 72, 84)
AMBER = display.create_pen(252, 182, 74)
HOME = display.create_pen(96, 166, 255)

# The ticket takes the club's colour, with whichever of these inks reads on it.
INK_LIGHT_RGB = (240, 242, 246)
INK_DARK_RGB = (14, 16, 22)
INK_LIGHT = display.create_pen(*INK_LIGHT_RGB)
INK_DARK = display.create_pen(*INK_DARK_RGB)
BLANK_TICKET_RGB = (50, 56, 72)          # before a crest has given us a colour
LIVE_CHIP = display.create_pen(196, 36, 52)   # 5.1:1 under INK_LIGHT

MARGIN = 16

# Badges are shrunk to this box once and cached. Everything is laid out around
# it, so one size covers both the score panel and the fixture rows.
BADGE_SIZE = 36
BADGE_GAP = 12

# The next opponent's crest on the ticket stub gets a bigger copy of its own.
# Only that one team is converted at this size, so it costs one extra
# download and decode each time the next opponent changes.
HERO_BADGE = 64

# --- Ambient LEDs -----------------------------------------------------------
#
# Presto has seven LEDs around the edge of the screen. Their order comes from
# the driver's ambient-light sampling points, which run anticlockwise from the
# bottom right:
#
#     4 --- 3 --- 2        left  = 4, 5, 6      right = 0, 1, 2
#     |           |        top centre = 3
#     5           1
#     |           |
#     6 --------- 0
#
# so a match can be shown with the home side lit on the left and the away side
# on the right, with the top centre blending the two.
LED_COUNT = 7
LED_LEFT = (4, 5, 6)
LED_RIGHT = (0, 1, 2)
LED_MIDDLE = 3

# How long each club colour stays up while no football is on.
LED_IDLE_CYCLE_S = 15 * 60

# A change fades the LEDs down, swaps colour, then fades back up. Each half
# takes this long.
LED_FADE_S = 1.2

# How often the fade is stepped. Anything smoother than this is wasted on
# LEDs behind a diffuser.
LED_TICK_MS = 80


def log(*args):
    if DEBUG:
        print(*args)


png = pngdec.PNG(display)
badges = BadgeCache(BADGE_SIZE, PANEL_RGB, log=log)
hero_badges = BadgeCache(HERO_BADGE, PANEL_RGB, log=log, limit=2)


# --- Time helpers -----------------------------------------------------------

# MicroPython on the RP2 counts from 2000-01-01; the API uses Unix time.
EPOCH_SHIFT = 946684800 if time.gmtime(0)[0] == 2000 else 0

# Seconds to add to Unix time to get the user's wall clock. football-data.org
# reports UTC only, so this conversion is ours to do.
tz_offset = int(UTC_OFFSET * 3600)


def now_unix():
    return time.time() + EPOCH_SHIFT


# time.time() is whole seconds on MicroPython, too coarse to fade with, so the
# LEDs run off the millisecond tick counter instead. CPython has no ticks_ms,
# hence the fallback for the desktop tests.
try:
    ticks_ms = time.ticks_ms
    ticks_diff = time.ticks_diff
except AttributeError:
    def ticks_ms():
        return int(time.monotonic() * 1000)

    def ticks_diff(a, b):
        return a - b


def days_from_civil(y, m, d):
    """Days since 1970-01-01 for a civil date (Howard Hinnant's algorithm)."""
    y -= 1 if m <= 2 else 0
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def parse_iso(s):
    """Split '2026-09-21T15:00:00Z' into parts plus its UTC offset."""
    year = int(s[0:4])
    month = int(s[5:7])
    day = int(s[8:10])
    hour = int(s[11:13])
    minute = int(s[14:16])
    offset = 0
    tail = s[19:]
    if tail and tail[0] in "+-":
        offset = int(tail[1:3]) * 3600 + int(tail[4:6]) * 60
        if tail[0] == "-":
            offset = -offset
    return year, month, day, hour, minute, offset


# Roboto-Medium.af carries only the 95 printable ASCII glyphs, so accented
# names would draw with gaps. Folding them down keeps "Atletico Madrid" and
# "Campeonato Brasileiro Serie A" readable.
ACCENTS = {
    "à": "a", "á": "a", "â": "a", "ã": "a", "ä": "a", "å": "a", "æ": "ae",
    "ç": "c", "è": "e", "é": "e", "ê": "e", "ë": "e",
    "ì": "i", "í": "i", "î": "i", "ï": "i",
    "ñ": "n", "ò": "o", "ó": "o", "ô": "o", "õ": "o", "ö": "o", "ø": "o",
    "ù": "u", "ú": "u", "û": "u", "ü": "u", "ý": "y", "ÿ": "y",
    "ß": "ss", "þ": "th", "ð": "d",
    "ā": "a", "ă": "a", "ą": "a", "ć": "c", "č": "c", "ď": "d", "đ": "d",
    "ē": "e", "ė": "e", "ę": "e", "ě": "e", "ğ": "g", "ħ": "h",
    "ī": "i", "į": "i", "ı": "i", "ł": "l", "ń": "n", "ň": "n", "ņ": "n",
    "ō": "o", "ő": "o", "œ": "oe", "ř": "r", "ś": "s", "š": "s", "ş": "s",
    "ť": "t", "ţ": "t", "ū": "u", "ů": "u", "ű": "u", "ų": "u",
    "ź": "z", "ż": "z", "ž": "z", "ș": "s", "ț": "t",
}


def to_ascii(text):
    """Fold a name onto the glyphs the font actually has."""
    out = ""
    for ch in text:
        if " " <= ch <= "~":
            out += ch
            continue
        lower = ch.lower()
        replacement = ACCENTS.get(lower)
        if replacement is None:
            continue                     # drop what we cannot represent
        out += replacement.upper() if ch != lower else replacement
    return out.strip() or "?"


def iso_to_unix(s):
    """Unix timestamp for an ISO date. football-data always sends UTC."""
    year, month, day, hour, minute, offset = parse_iso(s)
    return (days_from_civil(year, month, day) * 86400
            + hour * 3600 + minute * 60 - offset)


def civil_from_unix(ts):
    """Unix timestamp to (y, m, d, hour, minute, weekday index)."""
    days, rem = divmod(int(ts), 86400)
    hour, rem = divmod(rem, 3600)
    minute = rem // 60
    # Walk back from 1970 using the inverse of days_from_civil.
    z = days + 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    y += 1 if m <= 2 else 0
    return y, m, d, hour, minute, (days + 4) % 7


def format_time(hour, minute):
    if USE_24_HOUR:
        return "{:02d}:{:02d}".format(hour, minute)
    suffix = "AM" if hour < 12 else "PM"   # upper case: the heavy face has no lowercase
    display_hour = hour % 12
    if display_hour == 0:
        display_hour = 12
    return "{}:{:02d} {}".format(display_hour, minute, suffix)


def format_duration(seconds):
    """A short 'time until kick off' string."""
    if seconds < 0:
        seconds = 0
    minutes = seconds // 60
    if minutes < 60:
        return "in {}m".format(minutes)
    hours = minutes // 60
    if hours < 24:
        return "in {}h {}m".format(hours, minutes % 60)
    return "in {}d {}h".format(hours // 24, hours % 24)


# --- Persistent state -------------------------------------------------------

# Everything here lives in RAM only. Writing to flash while Presto's display
# loop is running on core1 has to lock that core out to halt XIP, and on
# hardware that deadlocks the board - screen frozen, USB dead. Nothing below
# needs to survive a reboot anyway: fixtures, results and badges are all
# re-fetched at startup, well inside the rate limit.
state = {
    "team_ids": {},       # secrets name -> resolved football-data team id
    "results": {},        # match id -> finished match, held for 24h
    "crests": {},         # team id -> crest URL, learned from the match data
    "recent_calls": [],   # timestamps of recent requests, for rate limiting
}


def calls_in_last_minute():
    now = now_unix()
    state["recent_calls"] = [t for t in state["recent_calls"] if now - t < 60]
    return len(state["recent_calls"])


def wait_for_slot(max_wait=75):
    """Block until a request slot frees up.

    Looking a team name up can mean walking several competitions in a row,
    which would otherwise trip the per-minute limit part way through and
    report the team as missing. Waiting is fine here: it only happens during
    startup, and only when names are used instead of ids.
    """
    waited = 0
    while calls_in_last_minute() >= REQUESTS_PER_MINUTE and waited < max_wait:
        time.sleep(3)
        waited += 3
    return waited


# --- API client -------------------------------------------------------------

class ApiError(Exception):
    pass


def api_get(endpoint, params=None):
    """GET an endpoint, spacing requests out to respect the rate limit."""
    if not FOOTBALL_DATA_TOKEN:
        raise ApiError("No FOOTBALL_DATA_TOKEN in secrets.py")

    # The free tier allows REQUESTS_PER_MINUTE; refuse rather than get a 429.
    if calls_in_last_minute() >= REQUESTS_PER_MINUTE:
        raise ApiError("Rate limit reached, backing off")

    url = API_HOST + endpoint
    if params:
        url += "?" + "&".join("{}={}".format(k, v) for k, v in params.items())

    log("GET", url)
    response = None
    try:
        response = requests.get(url, headers={"X-Auth-Token": FOOTBALL_DATA_TOKEN},
                                timeout=HTTP_TIMEOUT_S)
        state["recent_calls"].append(now_unix())

        if response.status_code == 429:
            raise ApiError("Rate limited by the server")
        if response.status_code in (401, 403):
            raise ApiError("Token rejected (HTTP {})".format(response.status_code))
        if response.status_code != 200:
            raise ApiError("HTTP {}".format(response.status_code))

        payload = response.json()
    finally:
        if response is not None:
            response.close()

    # Errors come back as a message field rather than a 200 body.
    message = payload.get("message") or payload.get("error")
    if message and "matches" not in payload:
        raise ApiError(str(message))

    return payload


def human_error(e):
    """Short on-screen text for a failure; raw socket errors mean nothing to a reader."""
    if isinstance(e, ApiError):
        return str(e)
    if isinstance(e, OSError):
        return OFFLINE
    return "Bad data from server - retrying"


OFFLINE = "No connection - retrying"


def status_text():
    """The header's failure line, or "" while nothing is failing."""
    if not failures:
        return ""
    messages = list(failures.values())
    if OFFLINE in messages and fresh_at:
        _, _, _, hour, minute, _ = civil_from_unix(fresh_at + tz_offset)
        return "Offline since {} - retrying".format(format_time(hour, minute))
    return messages[0]


def slim_fixture(entry, favourite_id):
    """Map a football-data match onto the fields we draw.

    Times arrive as UTC only.
    """
    home = entry["homeTeam"]
    away = entry["awayTeam"]
    competition = entry.get("competition") or {}
    score = entry.get("score") or {}
    full_time = score.get("fullTime") or {}
    half_time = score.get("halfTime") or {}

    ts = iso_to_unix(entry["utcDate"])

    # Remember the crests so badges need no extra lookup.
    for team in (home, away):
        if team.get("crest") and team.get("id"):
            state["crests"][team["id"]] = team["crest"]

    # The fixture list already carries everything the single-match endpoint
    # returns on the free tier, so keeping these here means opening a match's
    # detail view costs no extra request.
    referees = entry.get("referees") or []
    referee = ""
    for official in referees:
        if official.get("type") in (None, "REFEREE"):
            referee = to_ascii(official.get("name") or "")
            break

    return {
        "id": entry["id"],
        "ts": ts,
        "date": entry["utcDate"],
        "status": entry.get("status", "SCHEDULED"),
        "elapsed": entry.get("minute"),
        "league": to_ascii(competition.get("name", "")),
        "home": to_ascii(home.get("shortName") or home.get("name") or "?"),
        "home_id": home.get("id"),
        "away": to_ascii(away.get("shortName") or away.get("name") or "?"),
        "away_id": away.get("id"),
        "gh": full_time.get("home"),
        "ga": full_time.get("away"),
        "gh_ht": half_time.get("home"),
        "ga_ht": half_time.get("away"),
        "winner": score.get("winner"),
        "matchday": entry.get("matchday"),
        "stage": entry.get("stage"),
        "referee": referee,
        "fav": favourite_id,
        "finished_at": None,
    }


# Club-type words to ignore when matching a name, so "Manchester City"
# matches "Manchester City FC" and "Real Madrid" matches "Real Madrid CF".
CLUB_WORDS = ("fc", "afc", "cf", "sc", "ac", "as", "ss", "ssc", "us", "cd",
              "rc", "sv", "bv", "vfb", "vfl", "tsg", "fsv", "club", "calcio")


def normalise_team(name):
    """Lower-case, strip punctuation, and drop club-type words."""
    cleaned = ""
    for ch in name.lower():
        cleaned += ch if (ch.isalpha() or ch.isdigit()) else " "
    words = [w for w in cleaned.split() if w and w not in CLUB_WORDS]
    return " ".join(words)


def resolve_team(name):
    """Turn a team name into a football-data id, once per run."""
    if isinstance(name, int):
        return name
    key = str(name)
    if key in state["team_ids"]:
        return state["team_ids"][key]

    # The free tier has no search endpoint, so look through the teams of the
    # competitions it does cover. Exact matches win; a suffix-insensitive
    # match is the fallback so "Manchester City" finds "Manchester City FC".
    wanted = key.lower()
    wanted_norm = normalise_team(key)
    fallback = None

    for code in FREE_COMPETITIONS:
        try:
            wait_for_slot()
            payload = api_get("/competitions/{}/teams".format(code))
        except ApiError as e:
            log("Team lookup in", code, "failed:", e)
            continue

        for team in payload.get("teams", []):
            names = [team.get("name"), team.get("shortName"), team.get("tla")]
            if any(n and n.lower() == wanted for n in names):
                return _remember_team(key, team)
            if fallback is None and any(n and normalise_team(n) == wanted_norm
                                        for n in names if n):
                fallback = team

        if fallback is not None:
            return _remember_team(key, fallback)

    raise ApiError("No team matching '{}'".format(key))


def _remember_team(key, team):
    state["team_ids"][key] = team["id"]
    if team.get("crest"):
        state["crests"][team["id"]] = team["crest"]
    log("Resolved", key, "->", team["id"], team.get("name"))
    return team["id"]


def date_string(ts):
    year, month, day = civil_from_unix(ts)[0:3]
    return "{:04d}-{:02d}-{:02d}".format(year, month, day)


def fetch_team_matches(team_id, back=FIXTURE_LOOKBACK_DAYS, ahead=FIXTURE_WINDOW_DAYS):
    """One call per team: recent results, anything live, and what is next.

    The free tier has no "next N" shortcut, so we ask for a date window
    instead. Starting a couple of days back means a just-finished match is
    still in the response, which is what keeps a final score on screen.
    Live polls pass a narrow window: the full one is ~120 days of JSON.
    """
    now = now_unix()
    payload = api_get("/teams/{}/matches".format(team_id), {
        "dateFrom": date_string(now - back * 86400),
        "dateTo": date_string(now + ahead * 86400),
    })
    matches = payload.get("matches", [])
    fixtures = [slim_fixture(m, team_id) for m in matches]
    del payload, matches
    gc.collect()
    fixtures.sort(key=lambda f: f["ts"])
    return fixtures


# --- Fixture bookkeeping ----------------------------------------------------

schedule = {}            # team id -> list of upcoming fixtures
live_fixtures = {}       # fixture id -> fixture currently being watched
next_schedule_fetch = 0
next_live_poll = 0
live_failures = 0        # failed live polls in a row, for the retry backoff
# Each failing source ("live", "loop", or a team's fixtures) -> its error text,
# so a success elsewhere cannot hide it. Cleared only by that source's success.
failures = {}
fresh_at = 0             # when data last came in, for "Offline since"
dirty = True             # set whenever something on screen has changed

# --- Views ------------------------------------------------------------------

view = "dashboard"       # or "detail"
detail_fixture = None
detail_scroll = 0
detail_height = 0        # how tall the current detail content is
detail_opened_at = 0
detail_seen = False      # a match opened since boot: the header's tap hint goes
detail_h2h = {}          # match id -> [past meetings], or [] for none, or
                         # H2H_FAILED, or missing while it has not been fetched
h2h_wanted = None        # match id whose head to head still needs fetching
H2H_FAILED = "failed"
H2H_RETRY_S = 60
h2h_retry_at = 0

# Rectangles the dashboard drew, as (x, y, w, h, fixture), so a touch can be
# matched back to the card under it.
touch_targets = []


def all_known_fixtures():
    """Every upcoming fixture across all teams, de-duplicated and sorted."""
    merged = {}
    for fixtures in schedule.values():
        for fixture in fixtures:
            merged[fixture["id"]] = fixture
    # Live data is fresher than the cached schedule.
    for fixture_id, fixture in live_fixtures.items():
        merged[fixture_id] = fixture
    result = list(merged.values())
    result.sort(key=lambda f: f["ts"])
    return result


def held_results():
    """Finished matches still inside their 24 hour display window."""
    now = now_unix()
    stale = [fid for fid, f in state["results"].items()
             if now - (f.get("finished_at") or f["ts"]) > RESULT_HOLD_S]
    for fid in stale:
        del state["results"][fid]
    results = list(state["results"].values())
    results.sort(key=lambda f: f["ts"])
    return results


def remember_result(fixture):
    fixture = dict(fixture)
    fixture["finished_at"] = now_unix()
    state["results"][str(fixture["id"])] = fixture
    log("Stored final score:", fixture["home"], fixture["gh"], "-", fixture["ga"], fixture["away"])


def visible_fixtures():
    """The fixtures the screen can actually show: a featured one, then five.

    draw_screen picks from the same set, so this is what decides which badges
    are worth fetching.
    """
    now = now_unix()
    featured = held_results()[-1:] + [f for f in live_fixtures.values()
                                      if f["status"] in IN_PLAY]
    upcoming = [f for f in all_known_fixtures()
                if f["ts"] > now - PRE_KICKOFF_LEAD_S
                and f["status"] not in FINISHED
                and f["status"] not in ABANDONED]
    return featured + upcoming[:5]


def queue_badges():
    """Ask the cache for the badges that will actually be drawn.

    Only what is on screen: a season's worth of opponents would be twenty-odd
    downloads and conversions for fixtures months away, and each conversion
    costs real time and memory. The crest URL travels with the match data, so
    no extra lookup is needed.
    """
    wanted = []
    for fixture in visible_fixtures():
        for team_id in (fixture["home_id"], fixture["away_id"]):
            url = state["crests"].get(team_id)
            if team_id and url:
                wanted.append((team_id, url))
    badges.request(wanted)

    # The upcoming ticket's opponent, when no live or held match takes the ticket.
    if featured_fixture()[0] is None:
        now = now_unix()
        upcoming = [f for f in all_known_fixtures()
                    if f["ts"] > now - PRE_KICKOFF_LEAD_S
                    and f["status"] not in FINISHED and f["status"] not in ABANDONED]
        if upcoming:
            at_home = fixture_label(upcoming[0])[1]
            team_id = upcoming[0]["away_id" if at_home else "home_id"]
            url = state["crests"].get(team_id)
            if team_id and url:
                hero_badges.request([(team_id, url)])


def is_watchable(fixture, now):
    """True if this fixture could be in progress right now."""
    if fixture["status"] in FINISHED or fixture["status"] in ABANDONED:
        return False
    return (fixture["ts"] - PRE_KICKOFF_LEAD_S) <= now <= (fixture["ts"] + MATCH_MAX_WINDOW_S)


def featured_fixture():
    """The match to show in the big panel, if there is one."""
    in_play = [f for f in live_fixtures.values() if f["status"] in IN_PLAY]
    if in_play:
        in_play.sort(key=lambda f: f["ts"])
        return in_play[-1], True
    recent = held_results()
    if recent:
        return recent[-1], False
    return None, False


# --- Ambient LEDs -----------------------------------------------------------

led_colours = [(0, 0, 0)] * LED_COUNT    # what is lit, at full brightness
led_level = 0.0                          # 0 = dark, 1 = full
led_fading_out = False
led_written = None                       # last values sent, to skip no-op writes
led_last_tick = 0
led_next_cycle = 0
led_cycle_index = 0


def team_colour(team_id, index=0):
    """A club's colour, or None until its crest has been converted."""
    palette = badges.colours(team_id)
    if not palette:
        return None
    return palette[index % len(palette)]


def mix(first, second):
    return ((first[0] + second[0]) // 2,
            (first[1] + second[1]) // 2,
            (first[2] + second[2]) // 2)


def split_leds(home, away):
    """Home down the left, away down the right, blended across the top."""
    if home is None and away is None:
        return [(0, 0, 0)] * LED_COUNT
    if home is None:
        home = away
    if away is None:
        away = home

    colours = [(0, 0, 0)] * LED_COUNT
    for i in LED_LEFT:
        colours[i] = home
    for i in LED_RIGHT:
        colours[i] = away
    colours[LED_MIDDLE] = mix(home, away)
    return colours


def idle_palette():
    """Every colour we could cycle through while no football is on."""
    colours = []
    for team in FAVOURITE_TEAMS:
        team_id = state["team_ids"].get(str(team), team if isinstance(team, int) else None)
        if team_id is None:
            continue
        for colour in badges.colours(team_id):
            if colour not in colours:
                colours.append(colour)
    return colours


def desired_leds():
    """The colours the current state calls for, before fading is applied."""
    featured, is_live = featured_fixture()

    if featured is not None:
        home = team_colour(featured["home_id"])
        away = team_colour(featured["away_id"])
        if is_live:
            return split_leds(home, away)

        # Finished: the winner's colour all the way round. A draw has no
        # winner, so it keeps the two-sided split.
        goals_home, goals_away = featured["gh"], featured["ga"]
        if goals_home is not None and goals_away is not None and goals_home != goals_away:
            winner = home if goals_home > goals_away else away
            if winner is not None:
                return [winner] * LED_COUNT
        return split_leds(home, away)

    palette = idle_palette()
    if not palette:
        return [(0, 0, 0)] * LED_COUNT
    return [palette[led_cycle_index % len(palette)]] * LED_COUNT


def write_leds():
    global led_written
    level = led_level * LED_BRIGHTNESS
    values = [(int(r * level), int(g * level), int(b * level))
              for r, g, b in led_colours]
    if values == led_written:
        return                           # nothing moved, save the calls
    for i in range(LED_COUNT):
        presto.set_led_rgb(i, *values[i])
    led_written = values


def update_leds():
    """Step the fade. Called often; does nothing between ticks."""
    global led_level, led_fading_out, led_colours, led_last_tick
    global led_next_cycle, led_cycle_index

    if not LEDS_ENABLED:
        return

    now = ticks_ms()
    elapsed = ticks_diff(now, led_last_tick)
    if elapsed < LED_TICK_MS:
        return
    led_last_tick = now
    step = min(elapsed, 500) / (LED_FADE_S * 1000.0)

    # Advance the idle cycle when its turn is up. The first tick only starts
    # the clock, so the cycle opens on the first colour rather than the second.
    unix_now = now_unix()
    if led_next_cycle == 0:
        led_next_cycle = unix_now + LED_IDLE_CYCLE_S
    elif unix_now >= led_next_cycle:
        led_next_cycle = unix_now + LED_IDLE_CYCLE_S
        led_cycle_index += 1

    wanted = desired_leds()

    if led_fading_out:
        led_level -= step
        if led_level <= 0.0:
            led_level = 0.0
            led_colours = wanted
            led_fading_out = False
    elif wanted != led_colours and led_level > 0.0:
        led_fading_out = True            # phase out before showing the change
    else:
        led_colours = wanted
        led_level = min(1.0, led_level + step)

    write_leds()


# --- Touch ------------------------------------------------------------------

# A press has to move less than this to count as a tap rather than a drag.
TAP_SLOP = 12

# Leave a detail view on its own after this long with no touching, so the
# board goes back to being an ambient dashboard.
DETAIL_TIMEOUT_S = 90

touch_down = False
touch_start = (0, 0)
# The panel does not latch, so a tap made entirely inside a blocking fetch or
# crest decode is never seen; hold that work off this long after any touch.
TOUCH_QUIET_S = 2
last_touch_at = 0
touch_last_y = 0
touch_moved = False


def fixture_at(x, y):
    for left, top, width, height, fixture in touch_targets:
        if left <= x <= left + width and top <= y <= top + height:
            return fixture
    return None


def open_detail(fixture):
    global view, detail_fixture, detail_scroll, detail_opened_at, dirty
    global h2h_wanted, detail_seen
    view = "detail"
    detail_seen = True
    detail_fixture = fixture
    detail_scroll = 0
    detail_opened_at = now_unix()
    dirty = True
    entry = detail_h2h.get(fixture["id"])
    if entry is None:
        detail_h2h.clear()               # keep only the open match's, not every one ever opened
    if entry is None or entry == H2H_FAILED:
        h2h_wanted = fixture["id"]
    log("Opened detail for", fixture["home"], "v", fixture["away"])


def close_detail():
    global view, detail_fixture, detail_scroll, dirty, h2h_wanted
    view = "dashboard"
    detail_fixture = None
    detail_scroll = 0
    h2h_wanted = None
    dirty = True


def handle_touch():
    """Poll the screen and turn presses into taps and scrolls."""
    global touch_down, touch_start, touch_last_y, touch_moved
    global detail_scroll, dirty, detail_opened_at, last_touch_at

    presto.touch_poll()
    x, y, touched = presto.touch_a
    if touched:
        last_touch_at = now_unix()

    if touched and not touch_down:
        touch_down = True
        touch_start = (x, y)
        touch_last_y = y
        touch_moved = False
        if view == "detail":
            detail_opened_at = now_unix()
        return

    if touched and touch_down:
        if abs(y - touch_start[1]) > TAP_SLOP or abs(x - touch_start[0]) > TAP_SLOP:
            touch_moved = True
        # Drag to scroll, but only where there is more than a screenful.
        if view == "detail" and touch_moved:
            overflow = scroll_overflow(detail_height)
            if overflow:
                scrolled = min(max(0, detail_scroll + (touch_last_y - y)), overflow)
                if scrolled != detail_scroll:    # pinned at an end: no redraw
                    detail_scroll = scrolled
                    dirty = True
            detail_opened_at = now_unix()
        touch_last_y = y
        return

    if not touched and touch_down:
        touch_down = False
        if touch_moved:
            return                       # that was a scroll, not a tap
        if view == "detail":
            if touch_start[1] <= DETAIL_TOP:
                close_detail()
        else:
            fixture = fixture_at(*touch_start)
            if fixture is not None:
                open_detail(fixture)


def touch_idle():
    """Poll touch, then say whether work that can block may run now."""
    handle_touch()
    return not touch_down and now_unix() - last_touch_at >= TOUCH_QUIET_S


def fetch_h2h(match_id):
    """Past meetings for a match. One call, only when a detail view asks."""
    payload = api_get("/matches/{}/head2head".format(match_id), {"limit": 10})
    meetings = []
    for entry in payload.get("matches", []):
        score = entry.get("score") or {}
        full_time = score.get("fullTime") or {}
        if full_time.get("home") is None:
            continue
        year, month, day, _h, _m, _wd = civil_from_unix(iso_to_unix(entry["utcDate"]))
        winner = score.get("winner") or ""
        meetings.append({
            "when": "{} {} {}".format(day, MONTH_NAMES[month - 1], str(year)[2:]),
            "home": to_ascii(entry["homeTeam"].get("tla")
                             or entry["homeTeam"].get("shortName") or "?"),
            "away": to_ascii(entry["awayTeam"].get("tla")
                             or entry["awayTeam"].get("shortName") or "?"),
            "home_id": entry["homeTeam"].get("id"),
            "gh": full_time.get("home"),
            "ga": full_time.get("away"),
            # Normalised so h2h_record does not have to know the API's wording.
            "winner": "DRAW" if winner == "DRAW" else (
                "HOME" if winner == "HOME_TEAM" else "AWAY"),
        })
    return meetings


def poll_h2h():
    """Fetch the head to head a detail view is waiting on, if any."""
    global h2h_wanted, h2h_retry_at, dirty
    if h2h_wanted is None or now_unix() < h2h_retry_at:
        return
    if calls_in_last_minute() >= REQUESTS_PER_MINUTE - 1:
        return                           # leave room for the live polling
    match_id = h2h_wanted
    h2h_wanted = None
    try:
        detail_h2h[match_id] = fetch_h2h(match_id)
    except (ApiError, OSError, ValueError, KeyError) as e:
        log("Head to head failed:", e)
        detail_h2h[match_id] = H2H_FAILED  # say so, and try again in a minute
        h2h_wanted = match_id
        h2h_retry_at = now_unix() + H2H_RETRY_S
    dirty = True


# --- Call pacing ------------------------------------------------------------

# The free tier limits requests per minute rather than per day, so pacing is
# about spacing calls out. One call per team per minute while a match is on
# sits well inside the limit even with several teams.

def live_interval():
    """How long to wait before the next live poll."""
    teams = max(1, len(schedule))
    # Leave room for the occasional fixture refresh alongside the live polls.
    per_minute_budget = max(1, REQUESTS_PER_MINUTE - 2)
    interval = max(MIN_LIVE_INTERVAL_S,
                   int(60 * teams / per_minute_budget),
                   MIN_CALL_GAP_S * teams)
    return min(MAX_LIVE_INTERVAL_S, interval)


# --- Update logic -----------------------------------------------------------

def refresh_schedule(force=False):
    global next_schedule_fetch, fresh_at, dirty

    now = now_unix()
    if not force and now < next_schedule_fetch:
        return

    fetched_any = False
    for team in FAVOURITE_TEAMS:
        try:
            team_id = resolve_team(team)
            fixtures = fetch_team_matches(team_id)
            # The same call carries recent results, so pick those up here
            # rather than spending another request on them.
            for fixture in fixtures:
                if (fixture["status"] in FINISHED
                        and now - fixture["ts"] < RESULT_HOLD_S
                        and str(fixture["id"]) not in state["results"]):
                    fixture = dict(fixture)
                    fixture["finished_at"] = fixture["ts"]
                    state["results"][str(fixture["id"])] = fixture
            schedule[team_id] = [f for f in fixtures if f["status"] not in FINISHED]
            failures.pop(team, None)
            fetched_any = True
        except (ApiError, OSError, ValueError, KeyError) as e:
            failures[team] = human_error(e)
            log("Schedule fetch failed for", team, "-", e)

    # Always set the next attempt, successful or not - otherwise a failure
    # would be retried on every pass of the main loop. Any team still failing
    # brings it forward, so its fixtures are not left stale for hours.
    failing = any(team in failures for team in FAVOURITE_TEAMS)
    next_schedule_fetch = now + (SCHEDULE_RETRY_S if failing else SCHEDULE_REFRESH_S)
    dirty = True

    if fetched_any:
        fresh_at = now
        # A fixture we were watching may have vanished (postponed, or simply
        # played) - drop anything that is no longer live.
        for fixture_id in list(live_fixtures):
            if not is_watchable(live_fixtures[fixture_id], now):
                del live_fixtures[fixture_id]
        queue_badges()


def poll_live():
    """Fetch every in-progress match in a single call."""
    global next_live_poll, live_failures, fresh_at, dirty

    now = now_unix()
    if now < next_live_poll:
        return

    watching = [f for f in all_known_fixtures() if is_watchable(f, now)]
    if not watching:
        next_live_poll = now + 60
        if failures.pop("live", None):   # nothing left to retry
            dirty = True
        return

    # Which teams have something worth watching right now. football-data has
    # no "several matches by id" endpoint, so this is one call per team - but
    # only for teams actually playing.
    teams_playing = []
    for fixture in watching:
        team_id = fixture.get("fav")
        if team_id is not None and team_id not in teams_playing:
            teams_playing.append(team_id)

    updated = []
    failed = False
    for team_id in teams_playing:
        try:
            # Watched matches all sit within a day of now (see is_watchable).
            updated.extend(fetch_team_matches(team_id, 1, 1))
        except (ApiError, OSError, ValueError, KeyError) as e:
            failures["live"] = human_error(e)
            log("Live poll failed:", e)
            failed = True
            break

    if failed:
        # Retry soon - a live score must not sit frozen for the full interval.
        next_live_poll = now + min(MAX_LIVE_INTERVAL_S, LIVE_RETRY_S << min(live_failures, 5))
        live_failures += 1
        dirty = True
        return

    live_failures = 0
    failures.pop("live", None)
    fresh_at = now
    dirty = True
    needs_reschedule = False
    watched_ids = [f["id"] for f in watching]

    for fixture in updated:
        if fixture["id"] not in watched_ids:
            continue
        # Carry the favourite team through from the cached copy.
        for known in watching:
            if known["id"] == fixture["id"]:
                fixture["fav"] = known["fav"]
                break
        fixture["seen"] = now            # when this score was last confirmed
        live_fixtures[fixture["id"]] = fixture

        if fixture["status"] in FINISHED:
            remember_result(fixture)
            del live_fixtures[fixture["id"]]
            needs_reschedule = True
        elif fixture["status"] in ABANDONED:
            del live_fixtures[fixture["id"]]
            needs_reschedule = True

    next_live_poll = now + live_interval()
    log("Next live poll in", next_live_poll - now, "s")
    queue_badges()

    if needs_reschedule:
        # The finished match has dropped out of the upcoming list; pull a
        # fresh one so a fifth fixture appears behind it.
        refresh_schedule(force=True)


def live_age(fixture):
    """Minutes since a live score was confirmed, or 0 while it is still fresh."""
    now = now_unix()
    age = now - fixture.get("seen", now)
    # Two missed polls, so one quick failed retry does not flag it.
    return age // 60 if age > 2 * live_interval() + 60 else 0


# --- Drawing ----------------------------------------------------------------
#
# The screen is a ticket for the next match, printed in the club's colour.
# Before kick off it carries the countdown; once the match is on
# the same ticket becomes the scoreboard. Later fixtures sit beneath it as a
# strip of stubs on dark card stock.

current_font = BODY_FONT
heavy_missing = False


def font(size, heavy=False):
    """Pick a face and size. set_font loads the file, so only on a change."""
    global current_font, heavy_missing
    name = HEAVY_FONT if heavy and not heavy_missing else BODY_FONT
    if name == current_font:
        vector.set_font_size(size)
        return
    try:
        vector.set_font(name, size)
    except (OSError, ValueError):
        # BarlowCondensed-ExtraBold.af not uploaded: carry on in Medium rather than fail
        # every redraw.
        heavy_missing = True
        name = BODY_FONT
        vector.set_font(name, size)
    vector.set_font_letter_spacing(100)
    current_font = name


def heavy(size, text):
    """The heavy face for text it has glyphs for, Medium for anything else."""
    font(size, all(ch in HEAVY_GLYPHS for ch in text))


def rounded_rect(x, y, w, h, radius, pen):
    display.set_pen(pen)
    shape = Polygon()
    shape.rectangle(x, y, w, h, (radius, radius, radius, radius))
    vector.draw(shape)


def disc(x, y, r, pen):
    display.set_pen(pen)
    shape = Polygon()
    shape.circle(x, y, r)
    vector.draw(shape)


def fit_text(text, max_width):
    """Trim text with an ellipsis until it fits."""
    if vector.measure_text(text)[2] <= max_width:
        return text
    # Three dots: one reads as an abbreviation ("Nottingham Fo."), and the
    # fonts have no ellipsis glyph.
    while text and vector.measure_text(text + "...")[2] > max_width:
        text = text[:-1]
    return text.rstrip() + "..."


def draw_right(text, right_x, y):
    width = vector.measure_text(text)[2]
    vector.text(text, int(right_x - width), y)


def draw_centred(text, centre_x, y):
    width = vector.measure_text(text)[2]
    vector.text(text, int(centre_x - width / 2), y)


def initials_for(name):
    words = [w for w in name.split(" ") if w]
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return name[:3].upper() if name else "?"


def draw_badge(team_id, name, x, y, cache=None):
    """The team's badge, or its initials while the badge is still coming.

    `cache` picks the size; the hero crest falls back to the small one, centred,
    while its bigger copy is still being converted.
    """
    cache = cache or badges
    box = cache.size
    for source in (cache, badges):
        blob = source.buffer(team_id)
        if not blob:
            continue
        width, height = source.size_of(team_id)
        try:
            png.open_RAM(blob)
            png.decode(x + (box - width) // 2, y + (box - height) // 2)
            return
        except (OSError, RuntimeError, ValueError) as e:
            log("Badge would not draw:", team_id, "-", e)
            source.forget(team_id)

    radius = box // 2
    disc(x + radius, y + radius, radius, PANEL_EDGE)

    text = initials_for(name)
    # Three letters spill past the disc at full size; step down until they fit.
    size = box * 5 // 12
    font(size)
    while size > 10 and vector.measure_text(text)[2] > box - 8:
        size -= 1
        font(size)
    display.set_pen(INITIALS)
    draw_centred(text, x + radius, y + radius + size // 3)


def crest_edge(team_id):
    """A ring in the crest's own colour, lifted to 3:1, when that colour would
    vanish on card stock (Spurs navy, Juventus black); otherwise None."""
    colour = team_colour(team_id)
    if colour is None or contrast(colour, PANEL_RGB) >= 1.5:
        return None
    return display.create_pen(*visible_colour(colour, PANEL_RGB))


def draw_crest_well(team_id, name, cx, cy, cache=None):
    """A crest on a plate of card stock: crests are flattened onto PANEL_RGB,
    and the plate is square so the decoded image's corners stay inside it.
    The plate can only be card stock, so a dark crest gets a ring instead."""
    box = (cache or badges).size
    pad = 6 if cache is hero_badges else 4
    radius = 10 if cache is hero_badges else 8
    left, top, side = cx - box // 2 - pad, cy - box // 2 - pad, box + 2 * pad
    edge = crest_edge(team_id)
    if edge is not None:
        rounded_rect(left - 2, top - 2, side + 4, side + 4, radius + 2, edge)
    rounded_rect(left, top, side, side, radius, PANEL)
    draw_badge(team_id, name, cx - box // 2, cy - box // 2, cache)


def fixture_label(fixture):
    """Opponent name and whether our team is at home."""
    favourite = fixture.get("fav")
    if fixture["away_id"] == favourite:
        return fixture["home"], False
    return fixture["away"], True


def competition_line(fixture):
    """The competition, led by the followed club when there are several:
    "vs Chelsea" alone does not say whose match it is."""
    if len(FAVOURITE_TEAMS) < 2:
        return fixture["league"]
    ours = fixture["home"] if fixture.get("fav") == fixture["home_id"] else fixture["away"]
    return "{} - {}".format(ours, fixture["league"])


def fixture_when(fixture):
    """'Sat 27 Sep' and '15:00' in the user's timezone."""
    year, month, day, hour, minute, weekday = civil_from_unix(fixture["ts"] + tz_offset)
    delta = days_until(fixture["ts"])
    if delta == 0:
        date_text = "Today"
    elif delta == 1:
        date_text = "Tomorrow"
    else:
        date_text = "{} {} {}".format(DAY_NAMES[weekday], day, MONTH_NAMES[month - 1])
    return date_text, format_time(hour, minute)


def days_until(ts):
    """Calendar days from today to a timestamp, in the user's timezone."""
    year, month, day = civil_from_unix(ts + tz_offset)[0:3]
    ny, nm, nd = civil_from_unix(now_unix() + tz_offset)[0:3]
    return days_from_civil(year, month, day) - days_from_civil(ny, nm, nd)


def split_time(text):
    """'19:45' -> ('19:45', ''), '7:45 PM' -> ('7:45', 'PM')."""
    if text[-1:] == "M":
        return text[:-3], text[-2:]
    return text, ""


def countdown_parts(fixture, now):
    """(kicker, big, unit, subline) for the upcoming ticket."""
    seconds = fixture["ts"] - now
    date_text, time_text = fixture_when(fixture)
    hour = civil_from_unix(fixture["ts"] + tz_offset)[3]
    days = days_until(fixture["ts"])
    big, unit = split_time(time_text)

    if seconds <= 0:
        return "KICK OFF " + time_text.upper(), "NOW", "", "Waiting for the first score"
    if seconds < 3600:
        return "KICK OFF IN", str(max(1, seconds // 60)), "MIN", "Today  " + time_text
    if days == 0:
        kicker = "TONIGHT" if hour >= 17 else "TODAY"
        return kicker, big, unit, "Kick off " + format_duration(seconds)
    if days == 1:
        return "TOMORROW", big, unit, "Kick off " + format_duration(seconds)
    return "KICK OFF IN", str(days), "DAYS", "{}  {}".format(date_text, time_text)


# --- Colour ---------------------------------------------------------------

def luminance(colour):
    total = 0
    for value, weight in zip(colour, (0.2126, 0.7152, 0.0722)):
        value /= 255
        value = value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        total += weight * value
    return total


def contrast(first, second):
    a, b = luminance(first), luminance(second)
    if a < b:
        a, b = b, a
    return (a + 0.05) / (b + 0.05)


def blend(first, second, amount):
    """`amount` of the way from first to second."""
    return tuple(int(a + (b - a) * amount) for a, b in zip(first, second))


def visible_colour(colour, background=BACKGROUND_RGB, ratio=3):
    """Lighten a colour towards white until it reads at `ratio`:1 on the background."""
    needed = ratio * (luminance(background) + 0.05) - 0.05
    while luminance(colour) < needed:
        colour = tuple(c + (255 - c + 3) // 4 for c in colour)
    return colour


def team_pen(team_id, fallback):
    """A pen in the club's colour, falling back when no crest has arrived."""
    colour = team_colour(team_id)
    if colour is None:
        return fallback
    # Dark crests (Man City navy) vanish on the background otherwise.
    return display.create_pen(*visible_colour(colour))


def ticket_palette(team_id):
    """Pens (field, ink, soft ink, bar track) for a ticket in this club's colour.

    Any club, so nothing is assumed about the colour: the ink is whichever of
    light or dark reads at 4.5:1, and the field is nudged until it does and
    until the ticket still stands out from the background.
    """
    field = team_colour(team_id) if team_id is not None else None
    if field is None:
        field = BLANK_TICKET_RGB
    dark_ratio = contrast(field, INK_DARK_RGB)
    if dark_ratio >= 4.5 and dark_ratio > contrast(field, INK_LIGHT_RGB):
        ink = INK_DARK_RGB
    else:
        ink = INK_LIGHT_RGB
        while contrast(field, ink) < 4.5:
            field = blend(field, (0, 0, 0), 0.15)
        while contrast(field, BACKGROUND_RGB) < 1.6:
            lifted = blend(field, (255, 255, 255), 0.08)
            if contrast(lifted, ink) < 4.5:
                break
            field = lifted
    soft = ink
    for amount in (0.4, 0.3, 0.2):       # as quiet as 4.5:1 allows
        candidate = blend(ink, field, amount)
        if contrast(candidate, field) >= 4.5:
            soft = candidate
            break
    track = blend(field, ink, 0.3)
    return (display.create_pen(*field), display.create_pen(*ink),
            display.create_pen(*soft), display.create_pen(*track))


def draw_chip(text, cx, baseline, fill, ink):
    """A word on a filled pill, so it reads whatever the ticket colour is."""
    font(14)
    width = vector.measure_text(text)[2]
    rounded_rect(int(cx - width / 2) - 10, baseline - 17, int(width) + 20, 24, 12, fill)
    display.set_pen(ink)
    vector.text(text, int(cx - width / 2), baseline)


def draw_perforation_v(x, top, bottom):
    """Notches top and bottom and a dashed seam between, punched to the ground."""
    disc(x, top, NOTCH_R, BACKGROUND)
    disc(x, bottom, NOTCH_R, BACKGROUND)
    display.set_pen(BACKGROUND)
    for y in range(top + NOTCH_R + 6, bottom - NOTCH_R - 4, 12):
        display.rectangle(x - 1, y, 2, 6)


def draw_perforation_h(y, left, right, notches=False):
    if notches:
        disc(left, y, NOTCH_R, BACKGROUND)
        disc(right, y, NOTCH_R, BACKGROUND)
    display.set_pen(BACKGROUND)
    for x in range(left + NOTCH_R + 6, right - NOTCH_R - 4, 14):
        display.rectangle(x, y - 1, 7, 2)


# --- Home screen ----------------------------------------------------------

TICKET_TOP = 44
TICKET_H = 212
STUB_W = 128
PERFORATION_X = WIDTH - MARGIN - STUB_W
STUB_CX = WIDTH - MARGIN - STUB_W // 2
BODY_X = MARGIN + 20
BODY_RIGHT = PERFORATION_X - 20
NOTCH_R = 9
LIST_TOP = TICKET_TOP + TICKET_H + 12
ROW_H = 52
LIST_ROWS = 4


def draw_header():
    local_now = now_unix() + tz_offset
    _, month, day, hour, minute, weekday = civil_from_unix(local_now)

    font(22)
    display.set_pen(INK_LIGHT)
    clock = format_time(hour, minute)
    draw_right(clock, WIDTH - MARGIN, 28)
    right = WIDTH - MARGIN - vector.measure_text(clock)[2] - 16

    # A quiet note while badges are still arriving, so a first run looks like
    # progress rather than a fault; otherwise, until a match has been opened
    # once since boot, how to reach the detail view.
    status = status_text()
    loading = len(badges.pending) + len(hero_badges.pending)
    note = ""
    if loading:
        note = "{} badges loading".format(loading)
    elif touch_targets and not detail_seen and not status:
        note = "Tap a match for details"
    if note:
        font(15)
        display.set_pen(MUTED)
        draw_right(note, right, 27)
        right -= vector.measure_text(note)[2] + 16

    if status:
        font(16)
        display.set_pen(AMBER)
        vector.text(fit_text("! " + status, right - MARGIN), MARGIN, 27)
    else:
        font(18)
        display.set_pen(MUTED)
        vector.text("{} {} {}".format(DAY_NAMES[weekday], day, MONTH_NAMES[month - 1]),
                    MARGIN, 28)


def draw_ticket_shape(field, y=TICKET_TOP, height=TICKET_H, stub=True):
    rounded_rect(MARGIN, y, WIDTH - 2 * MARGIN, height, 12, field)
    if stub:                             # no perforation without a seam
        draw_perforation_v(PERFORATION_X, y, y + height)


def draw_upcoming_ticket(fixture, now):
    """The next match: countdown on the body, opponent's crest on the stub."""
    y = TICKET_TOP
    field, ink, soft, _track = ticket_palette(fixture.get("fav"))
    draw_ticket_shape(field)
    touch_targets.append((MARGIN, y, WIDTH - 2 * MARGIN, TICKET_H, fixture))

    opponent, at_home = fixture_label(fixture)
    opponent_id = fixture["away_id"] if at_home else fixture["home_id"]
    kicker, big, unit, subline = countdown_parts(fixture, now)
    room = BODY_RIGHT - BODY_X

    font(14)
    display.set_pen(soft)
    vector.text(fit_text(competition_line(fixture).upper(), room), BODY_X, y + 32)
    vector.text(kicker, BODY_X, y + 94)
    font(17)
    vector.text(fit_text(subline, room), BODY_X, y + 198)
    font(24)
    display.set_pen(ink)
    vector.text(fit_text("{} {}".format("vs" if at_home else "at", opponent), room),
                BODY_X, y + 66)

    draw_crest_well(opponent_id, opponent, STUB_CX, y + 88, hero_badges)

    display.set_pen(ink)
    heavy(22, "AWAY")
    draw_centred("HOME" if at_home else "AWAY", STUB_CX, y + 168)
    heavy(100, big)
    vector.text(big, BODY_X - 2, y + 166)
    if unit:
        left = BODY_X - 2 + vector.measure_text(big)[2] + 16   # a space at this size
        heavy(36, unit)
        vector.text(unit, int(left), y + 166)


def live_badge(fixture):
    """(chip text, big stub text, fraction of 90 minutes) for a match on now."""
    elapsed = fixture.get("elapsed")
    if fixture["status"] == "PAUSED":
        return "HALF TIME", "HT", 0.5
    if elapsed is not None:
        return "LIVE", "{}'".format(elapsed), min(elapsed, 90) / 90
    return "LIVE", "ON", 0


def draw_score_ticket(fixture, is_live):
    """A match on now, or a held result: scoreboard body, minute on the stub."""
    y = TICKET_TOP
    field, ink, soft, track = ticket_palette(fixture.get("fav"))
    draw_ticket_shape(field)
    touch_targets.append((MARGIN, y, WIDTH - 2 * MARGIN, TICKET_H, fixture))

    font(14)
    display.set_pen(soft)
    vector.text(fit_text(fixture["league"].upper(), BODY_RIGHT - BODY_X), BODY_X, y + 32)

    # The half time score says which half the goals came in.
    if (fixture.get("gh_ht") is not None and fixture.get("ga_ht") is not None
            and fixture["status"] != "PAUSED"):
        font(15)
        vector.text("HALF TIME  {} - {}".format(fixture["gh_ht"], fixture["ga_ht"]),
                    BODY_X, y + 200)

    rows = ((fixture["home_id"], fixture["home"], fixture["gh"], y + 78),
            (fixture["away_id"], fixture["away"], fixture["ga"], y + 148))
    for team_id, name, _goals, cy in rows:
        draw_crest_well(team_id, name, BODY_X + 22, cy)

    # A result quietens the losing side; the numbers still say who won. An
    # old live score is quietened whole, so it does not read as current.
    age = live_age(fixture) if is_live else 0
    if age:
        ink = soft
    pens = [ink, ink]
    home_goals, away_goals = fixture["gh"], fixture["ga"]
    if not is_live and home_goals is not None and away_goals is not None:
        if home_goals != away_goals:
            pens[0 if home_goals < away_goals else 1] = soft

    heavy(80, "0")                      # cap height 46: centred on the crest
    widths = []
    for (_team_id, _name, goals, cy), pen in zip(rows, pens):
        text = "-" if goals is None else str(goals)
        widths.append(vector.measure_text(text)[2])
        display.set_pen(pen)
        draw_right(text, BODY_RIGHT, cy + 23)

    font(22)
    for (_team_id, name, _goals, cy), width, pen in zip(rows, widths, pens):
        display.set_pen(pen)
        vector.text(fit_text(name, BODY_RIGHT - width - 14 - (BODY_X + 56)),
                    BODY_X + 56, cy + 8)

    # The stub: status, the minute, how far through the ninety it is.
    if is_live:
        chip, big, progress = live_badge(fixture)
        draw_chip(chip, STUB_CX, y + 42, LIVE_CHIP, INK_LIGHT)
    else:
        chip, big, progress = "FULL TIME", "FT", 1
        font(14)
        display.set_pen(soft)
        draw_centred(chip, STUB_CX, y + 42)

    if is_live and not age:              # how far through the ninety minutes
        bar_w = 88
        rounded_rect(STUB_CX - bar_w // 2, y + 140, bar_w, 6, 3, track)
        if progress:
            rounded_rect(STUB_CX - bar_w // 2, y + 140, max(6, int(bar_w * progress)), 6, 3, ink)

    if age:                              # do not pass an old score off as current
        draw_chip("{} MIN OLD".format(age), STUB_CX, y + 186, AMBER, INK_DARK)

    display.set_pen(ink)
    heavy(64 if len(big) <= 3 else 52, big)
    draw_centred(big, STUB_CX, y + 118)


def draw_empty_ticket():
    """No match to show: a lone ticket, centred on the stand, that says what
    is missing, for which club, and when it will look again."""
    y = (TICKET_TOP + HEIGHT - TICKET_H) // 2
    club_id = next(iter(schedule), None)     # the club's colour, once its crest is in
    field, ink, soft, _track = ticket_palette(club_id)
    named = [str(team) for team in FAVOURITE_TEAMS if not isinstance(team, int)]
    clubs = ", ".join(named) or ("YOUR CLUB" if len(FAVOURITE_TEAMS) == 1 else "YOUR CLUBS")
    if not FAVOURITE_TEAMS:
        clubs, big, line = "SETUP", "NO TEAMS", "Set FAVOURITE_TEAMS in secrets.py"
    elif failures:
        big, line = "NO FIXTURES YET", "The fixture list did not load"
    else:
        big, line = "NO FIXTURES", "Nothing in the next {} days".format(FIXTURE_WINDOW_DAYS)
    stub = bool(FAVOURITE_TEAMS) and next_schedule_fetch > now_unix()
    draw_ticket_shape(field, y, stub=stub)
    room = (BODY_RIGHT if stub else WIDTH - BODY_X) - BODY_X

    font(14)
    display.set_pen(soft)
    vector.text(fit_text(clubs.upper(), room), BODY_X, y + 32)
    font(17)
    vector.text(fit_text(line, room), BODY_X, y + 160)

    if stub:                             # the stub carries when it looks again
        _, _, _, hour, minute, _ = civil_from_unix(next_schedule_fetch + tz_offset)
        font(14)
        draw_centred("CHECKS AGAIN", STUB_CX, y + 92)
        when = format_time(hour, minute).upper()
        display.set_pen(ink)
        heavy(40, when)
        draw_centred(when, STUB_CX, y + 136)

    display.set_pen(ink)
    size = 64
    heavy(size, big)
    while size > 40 and vector.measure_text(big)[2] > room:   # "NO FIXTURES YET"
        size -= 4
        heavy(size, big)
    vector.text(big, BODY_X - 2, y + 118)


def draw_fixture_list(rows, top):
    """Later fixtures as a strip of stubs, a perforation between each."""
    if not rows:
        return
    rounded_rect(MARGIN, top, WIDTH - 2 * MARGIN, len(rows) * ROW_H, 12, PANEL)
    text_x = MARGIN + 12 + BADGE_SIZE + BADGE_GAP
    room = WIDTH - MARGIN - 12 - 96 - text_x
    times = []

    for index, fixture in enumerate(rows):
        row_top = top + index * ROW_H
        touch_targets.append((MARGIN, row_top, WIDTH - 2 * MARGIN, ROW_H, fixture))
        if index:
            draw_perforation_h(row_top, MARGIN, WIDTH - MARGIN)

        opponent, at_home = fixture_label(fixture)
        opponent_id = fixture["away_id"] if at_home else fixture["home_id"]
        date_text, time_text = fixture_when(fixture)
        times.append((" ".join(split_time(time_text)).strip(), row_top + 25))

        draw_crest_well(opponent_id, opponent, MARGIN + 12 + BADGE_SIZE // 2, row_top + ROW_H // 2)

        font(19)
        display.set_pen(INK_LIGHT)
        vector.text(fit_text("{} {}".format("vs" if at_home else "at", opponent), room),
                    text_x, row_top + 24)
        font(14)
        display.set_pen(MUTED)
        vector.text(fit_text(competition_line(fixture), room), text_x, row_top + 43)
        draw_right(date_text, WIDTH - MARGIN - 14, row_top + 43)

    # All the kick off times in one go, so the face switches once.
    display.set_pen(INK_LIGHT)
    for text, baseline in times:
        heavy(22, text)
        draw_right(text, WIDTH - MARGIN - 14, baseline)


def draw_screen():
    display.set_pen(BACKGROUND)
    display.clear()
    del touch_targets[:]

    now = now_unix()
    featured, is_live = featured_fixture()

    upcoming = [f for f in all_known_fixtures()
                if f["ts"] > now - PRE_KICKOFF_LEAD_S
                and f["status"] not in FINISHED
                and f["status"] not in ABANDONED]
    if featured is not None:
        upcoming = [f for f in upcoming if f["id"] != featured["id"]]
        draw_score_ticket(featured, is_live)
    elif upcoming:
        draw_upcoming_ticket(upcoming.pop(0), now)
    else:
        draw_empty_ticket()

    draw_fixture_list(upcoming[:LIST_ROWS], LIST_TOP)
    draw_header()
    font(22)                             # leave the body face selected
    presto.update()


# --- Detail view ------------------------------------------------------------
#
# Touching a card opens the match behind it. The free tier does not carry
# goal, card or substitution events - only the half time and full time
# scores - so a played match is drawn as a timeline of the two halves with a
# marker per goal on the scoring side. Everything else that is available
# (head to head, the referee, the matchday) fills out the rest.

DETAIL_TOP = 48                  # below the back bar
GOAL_DOT = 7

# Row heights down the timeline. Each row centres its own content, so these
# are what keep labels, dots and notes clear of one another.
TIMELINE_LABEL_H = 30
TIMELINE_GOALS_H = 32
TIMELINE_NOTE_H = 46             # roomier: it sits between two labels

# A scrollbar down the right edge, so it is visible that there is more below.
SCROLLBAR_W = 4
SCROLLBAR_MIN_THUMB = 30

# Overflow smaller than this is the last row's padding poking past the edge.
# Not worth a scrollbar, and not worth letting the view move.
SCROLL_SLACK = 14

DETAIL_TICKET_H = 156
DETAIL_SEAM = 112                # the perforation above the status strip


def draw_back_bar():
    """The bar along the top of a detail view, with its touch target."""
    display.set_pen(BACKGROUND)
    bar = Polygon()
    bar.rectangle(0, 0, WIDTH, DETAIL_TOP)
    vector.draw(bar)

    font(22)
    display.set_pen(INK_LIGHT)
    vector.text("<", MARGIN, 32)
    vector.text("Back", MARGIN + 20, 32)

    local_now = now_unix() + tz_offset
    _, _, _, hour, minute, _ = civil_from_unix(local_now)
    clock = format_time(hour, minute)
    display.set_pen(MUTED)
    draw_right(clock, WIDTH - MARGIN, 32)

    status = status_text()
    if status:                           # the header's failure line, compact
        right = WIDTH - MARGIN - vector.measure_text(clock)[2] - 16
        font(16)
        display.set_pen(AMBER)
        draw_right(fit_text("! " + status, right - MARGIN - 90), right, 31)


def scroll_overflow(content_height):
    """How far the content can move, ignoring a hair of bottom padding."""
    overflow = content_height - (HEIGHT - DETAIL_TOP)
    return overflow if overflow > SCROLL_SLACK else 0


def draw_scrollbar(content_height):
    """A thumb down the right edge showing there is more, and where you are."""
    overflow = scroll_overflow(content_height)
    if not overflow:
        return

    visible = HEIGHT - DETAIL_TOP
    track_top = DETAIL_TOP + 6
    track_height = visible - 12
    x = WIDTH - SCROLLBAR_W - 5

    display.set_pen(PANEL)
    track = Polygon()
    track.rectangle(x, track_top, SCROLLBAR_W, track_height, (2, 2, 2, 2))
    vector.draw(track)

    thumb_height = max(SCROLLBAR_MIN_THUMB,
                       int(track_height * visible / content_height))
    travel = track_height - thumb_height
    offset = int(travel * detail_scroll / overflow) if overflow else 0

    display.set_pen(MUTED)
    thumb = Polygon()
    thumb.rectangle(x, track_top + offset, SCROLLBAR_W, thumb_height, (2, 2, 2, 2))
    vector.draw(thumb)


def match_state(fixture):
    """'upcoming', 'live' or 'played'."""
    if fixture["status"] in IN_PLAY:
        return "live"
    if fixture["status"] in FINISHED:
        return "played"
    return "upcoming"


def draw_detail_header(fixture, y):
    """The match ticket: crests, names, score or kick off, a status strip."""
    height = DETAIL_TICKET_H
    field, ink, soft, _track = ticket_palette(fixture.get("fav"))
    rounded_rect(MARGIN, y, WIDTH - 2 * MARGIN, height, 12, field)
    draw_perforation_h(y + DETAIL_SEAM, MARGIN, WIDTH - MARGIN, notches=True)

    state_name = match_state(fixture)
    centre = WIDTH // 2
    home_cx, away_cx = BODY_X + 22, WIDTH - BODY_X - 22
    draw_crest_well(fixture["home_id"], fixture["home"], home_cx, y + 40)
    draw_crest_well(fixture["away_id"], fixture["away"], away_cx, y + 40)

    # Names under their crest, each kept to its own side of the score.
    font(17)
    display.set_pen(ink)
    room = centre - BODY_X - 64
    vector.text(fit_text(fixture["home"], room), BODY_X, y + 90)
    draw_right(fit_text(fixture["away"], room), WIDTH - BODY_X, y + 90)

    # The status strip below the perforation.
    pen = soft
    chip = None
    if state_name == "live":
        label, _big, _progress = live_badge(fixture)
        if label == "LIVE" and fixture.get("elapsed") is not None:
            label = "LIVE  {}'".format(fixture["elapsed"])
        chip = LIVE_CHIP
        age = live_age(fixture)
        if age:
            label, chip = "{} - {} MIN OLD".format(label, age), AMBER
    elif state_name == "played":
        label = "FULL TIME"
    else:
        label = "{} - Kick off {}".format(fixture["league"],
                                          format_duration(fixture["ts"] - now_unix()))
    if chip is not None:
        draw_chip(label, centre, y + DETAIL_SEAM + 30, chip,
                  INK_DARK if chip == AMBER else INK_LIGHT)
    else:
        font(15)
        display.set_pen(pen)
        draw_centred(fit_text(label, WIDTH - 2 * BODY_X), centre, y + DETAIL_SEAM + 28)

    # Score in the middle, or the kick off time before it starts.
    display.set_pen(ink)
    if state_name == "upcoming":
        date_text, time_text = fixture_when(fixture)
        font(14)
        display.set_pen(soft)
        draw_centred(date_text.upper(), centre, y + 34)
        big, unit = split_time(time_text)
        display.set_pen(ink)
        heavy(48, big + unit)
        draw_centred((big + " " + unit).strip(), centre, y + 80)
    else:
        middle = "{}-{}".format("-" if fixture["gh"] is None else fixture["gh"],
                                "-" if fixture["ga"] is None else fixture["ga"])
        if state_name == "live" and live_age(fixture):
            display.set_pen(soft)        # an old score, quietened like the stub's
        heavy(68, middle)
        draw_centred(middle, centre, y + 60)  # cap centred on the crests

    return height


def goal_split(fixture):
    """Goals per half for each side, as ((h1, a1), (h2, a2)).

    Only the half time and full time scores are published, so we know how
    many goals each side scored in each half but not when or by whom.
    """
    goals_home = fixture.get("gh") or 0
    goals_away = fixture.get("ga") or 0
    half_home = fixture.get("gh_ht")
    half_away = fixture.get("ga_ht")
    if half_home is None or half_away is None:
        # Half time not published: attribute everything to one band.
        return (goals_home, goals_away), (0, 0)
    second_home = max(0, goals_home - half_home)
    second_away = max(0, goals_away - half_away)
    return (half_home, half_away), (second_home, second_away)


def draw_goal_dots(count, y, on_left, colour):
    """A dot per goal, marching outwards from the centre line."""
    centre = WIDTH // 2
    display.set_pen(colour)
    for i in range(min(count, 6)):
        offset = 26 + i * (GOAL_DOT * 2 + 8)
        x = centre - offset if on_left else centre + offset
        dot = Polygon()
        dot.circle(x, y, GOAL_DOT)
        vector.draw(dot)
    if count > 6:
        font(14)
        display.set_pen(colour)
        extra = "+{}".format(count - 6)
        offset = 26 + 6 * (GOAL_DOT * 2 + 8)
        x = centre - offset if on_left else centre + offset
        vector.text(extra, int(x - 8), y + 5)


def draw_timeline(fixture, y):
    """The two halves down a centre line, a dot per goal on the scoring side.

    Laid out as a list of rows with explicit heights, and each row's content
    centred within its own band. Spacing is the layout's business, not each
    element's, which is what stops a label landing on top of its neighbour.
    """
    centre = WIDTH // 2
    first, second = goal_split(fixture)
    state_name = match_state(fixture)
    home_pen = team_pen(fixture["home_id"], HOME)
    away_pen = team_pen(fixture["away_id"], LIVE_RED)
    scored = first[0] + first[1] + second[0] + second[1]

    def centred(text, at_y, pen, size):
        """Text on the line, with the line punched out behind it."""
        font(size)
        width = vector.measure_text(text)[2]
        display.set_pen(BACKGROUND)
        block = Polygon()
        block.rectangle(int(centre - width / 2) - 8, at_y - size + 2,
                        int(width) + 16, size + 6)
        vector.draw(block)
        display.set_pen(pen)
        vector.text(text, int(centre - width / 2), at_y)

    # (kind, value, pen, row height)
    rows = [("label", "KICK OFF", MUTED, TIMELINE_LABEL_H)]

    if scored:
        rows.append(("goals", first, None, TIMELINE_GOALS_H))
    else:
        rows.append(("note", "No goals yet" if state_name == "live" else "Goalless",
                     MUTED, TIMELINE_NOTE_H))

    if state_name == "played" or fixture.get("gh_ht") is not None:
        rows.append(("label", "HALF TIME  {} - {}".format(
            fixture.get("gh_ht") if fixture.get("gh_ht") is not None else 0,
            fixture.get("ga_ht") if fixture.get("ga_ht") is not None else 0),
            INK_LIGHT, TIMELINE_LABEL_H))
        if scored:
            rows.append(("goals", second, None, TIMELINE_GOALS_H))

    if state_name == "played":
        rows.append(("label", "FULL TIME  {} - {}".format(fixture.get("gh") or 0,
                                                          fixture.get("ga") or 0),
                     INK_LIGHT, TIMELINE_LABEL_H))
    else:
        elapsed = fixture.get("elapsed")
        rows.append(("label", "{}'".format(elapsed) if elapsed else "IN PLAY",
                     INK_LIGHT, TIMELINE_LABEL_H))

    height = sum(row[3] for row in rows)

    display.set_pen(PANEL_EDGE)
    line = Polygon()
    line.rectangle(centre - 1, y, 3, height)
    vector.draw(line)

    at = y
    for kind, value, pen, row_height in rows:
        middle = at + row_height // 2
        if kind == "label":
            centred(value, middle + 5, pen, 14)
        elif kind == "note":
            centred(value, middle + 5, pen, 15)
        else:
            if value[0]:
                draw_goal_dots(value[0], middle, True, home_pen)
            if value[1]:
                draw_goal_dots(value[1], middle, False, away_pen)
        at += row_height

    return height


def h2h_side(fixture):
    """Whose point of view the head to head is shown from.

    Your own club, when it is playing - "won 3" is only meaningful if you
    know who won. Otherwise the home side.
    """
    favourite = fixture.get("fav")
    if favourite in (fixture["home_id"], fixture["away_id"]):
        return favourite
    return fixture["home_id"]


def h2h_record(fixture, meetings):
    """Wins, draws and losses from h2h_side's point of view."""
    side = h2h_side(fixture)
    won = drawn = lost = 0
    for meeting in meetings:
        if meeting["winner"] == "DRAW":
            drawn += 1
        elif (meeting["winner"] == "HOME") == (meeting["home_id"] == side):
            won += 1
        else:
            lost += 1
    return won, drawn, lost


def draw_h2h(fixture, y):
    """Head to head: the record, then the recent meetings."""
    entry = detail_h2h.get(fixture["id"])
    start = y

    side = h2h_side(fixture)
    side_name = fixture["home"] if side == fixture["home_id"] else fixture["away"]

    font(14)
    display.set_pen(MUTED)
    vector.text(fit_text("HEAD TO HEAD - {}".format(side_name.upper()),
                         WIDTH - 2 * MARGIN - 70), MARGIN, y + 12)

    if not entry or entry == H2H_FAILED:
        font(15)
        if entry == H2H_FAILED:
            display.set_pen(AMBER)
            text = "Couldn't load head to head - retrying"
        else:
            display.set_pen(MUTED)
            text = "Loading..." if entry is None else "No previous meetings"
        vector.text(fit_text(text, WIDTH - 2 * MARGIN), MARGIN, y + 40)
        return 56

    draw_right("last {}".format(len(entry)), WIDTH - MARGIN, y + 12)

    won, drawn, lost = h2h_record(fixture, entry)
    y += 26
    rounded_rect(MARGIN, y, WIDTH - 2 * MARGIN, 70, 12, PANEL)
    third = (WIDTH - 2 * MARGIN) // 3
    cells = ((won, "won"), (drawn, "drawn"), (lost, "lost"))
    font(15)
    display.set_pen(MUTED)
    for index, (_value, label) in enumerate(cells):
        draw_centred(label, MARGIN + third * index + third // 2, y + 58)
    display.set_pen(PANEL_EDGE)
    for index in (1, 2):
        display.rectangle(MARGIN + third * index, y + 14, 1, 42)
    display.set_pen(INK_LIGHT)
    for index, (value, _label) in enumerate(cells):
        heavy(34, str(value))
        draw_centred(str(value), MARGIN + third * index + third // 2, y + 38)
    y += 96

    font(15)
    for meeting in entry[:6]:
        display.set_pen(MUTED)
        vector.text(meeting["when"], MARGIN, y)
        display.set_pen(INK_LIGHT)
        line = "{} {}-{} {}".format(meeting["home"], meeting["gh"],
                                    meeting["ga"], meeting["away"])
        draw_right(fit_text(line, WIDTH - 2 * MARGIN - 110), WIDTH - MARGIN, y)
        y += 24

    return y - start


def draw_detail_footer(fixture, y):
    """Competition, matchday and referee - whatever we happen to know."""
    bits = []
    if fixture.get("league"):
        bits.append(fixture["league"])
    if fixture.get("matchday"):
        bits.append("Matchday {}".format(fixture["matchday"]))
    lines = []
    if bits:
        lines.append(" - ".join(bits))
    if fixture.get("referee"):
        lines.append("Referee: {}".format(fixture["referee"]))

    font(14)
    display.set_pen(MUTED)
    for line in lines:
        vector.text(fit_text(line, WIDTH - 2 * MARGIN), MARGIN, y + 12)
        y += 20
    return len(lines) * 20 + 8


def draw_detail():
    """The whole detail screen, honouring the scroll offset."""
    fixture = detail_fixture
    if fixture is not None:
        # Draw the latest copy, not the snapshot from when it was opened.
        fixture_id = fixture["id"]
        fixture = state["results"].get(str(fixture_id)) or next(
            (f for f in all_known_fixtures() if f["id"] == fixture_id), fixture)
    display.set_pen(BACKGROUND)
    display.clear()

    if fixture is None:
        draw_back_bar()
        presto.update()
        return 0

    y = DETAIL_TOP + 8 - detail_scroll
    y += draw_detail_header(fixture, y) + 18

    if match_state(fixture) == "upcoming":
        y += draw_detail_footer(fixture, y) + 6
        y += draw_h2h(fixture, y) + 8
    else:
        y += draw_timeline(fixture, y) + 22
        y += draw_detail_footer(fixture, y) + 6
        y += draw_h2h(fixture, y) + 8

    content_height = y + detail_scroll - DETAIL_TOP

    draw_scrollbar(content_height)
    # The bar is drawn last so scrolled content slides underneath it.
    draw_back_bar()
    presto.update()
    return content_height


def show_message(text):
    display.set_pen(BACKGROUND)
    display.clear()
    font(22)
    display.set_pen(INK_LIGHT)
    vector.text(text, MARGIN, HEIGHT // 2, max_width=WIDTH - 2 * MARGIN)
    presto.update()


# --- Startup ----------------------------------------------------------------

show_message("Connecting...")

# Keep trying: a router that is still booting after a power cut comes back.
while True:
    try:
        presto.connect()
        break
    except (ValueError, ImportError, RuntimeError, OSError) as e:
        log("WiFi failed:", e)
        if isinstance(e, (ValueError, ImportError)):
            show_message("No WiFi - check secrets.py.\nRetrying...")
        else:
            show_message("No WiFi - retrying...")
        time.sleep(10)

show_message("Getting the time...")
while True:
    try:
        ntptime.settime()
        break
    except OSError as e:
        log("NTP failed:", e)
        show_message("Could not get the time.\nRetrying...")
        time.sleep(5)

import network  # noqa: E402 - only needed once the board is online
wlan = network.WLAN(network.STA_IF)
try:
    from secrets import WIFI_PASSWORD, WIFI_SSID
except ImportError:
    WIFI_SSID = None

show_message("Loading fixtures...")
refresh_schedule(force=True)
queue_badges()
gc.collect()

# --- Main loop --------------------------------------------------------------

# Everything on screen is minute-resolution - the clock, the kick off times and
# the countdown - so there is no reason to redraw more often than that, or when
# something actually changes.
last_minute = None
retry_at = 0             # after a loop error, hold off the work until then
next_wifi_check = 0
next_ntp_sync = now_unix() + 24 * 60 * 60

while True:
    try:
        now = now_unix()

        # A dropped connection is not rejoined by itself. wlan.connect returns
        # at once, so the screen and LEDs keep going while it rejoins.
        if now >= next_wifi_check:
            next_wifi_check = now + 60
            if WIFI_SSID and not wlan.isconnected():
                log("WiFi down, reconnecting")
                wlan.connect(WIFI_SSID, WIFI_PASSWORD)

        # The RTC drifts; resync daily, and hourly while that fails.
        if now >= next_ntp_sync and wlan.isconnected():
            try:
                ntptime.settime()
                next_ntp_sync = now_unix() + 24 * 60 * 60
            except OSError as e:
                log("NTP resync failed:", e)
                next_ntp_sync = now + 60 * 60

        # Touch is polled before each step that can block, and the step is
        # skipped while someone is touching, so taps and scrolls stay fluid.
        if now >= retry_at and touch_idle():
            refresh_schedule()
        if now >= retry_at and touch_idle():
            poll_live()

        # One badge per pass, so the first run fills in gradually instead
        # of blocking on a season's worth of opponents.
        if now >= retry_at and touch_idle():
            if badges.pending:
                if badges.process_one():
                    dirty = True
            elif hero_badges.process_one():
                dirty = True

        handle_touch()

        # Drop back to the dashboard if a detail view is left untouched.
        if view == "detail" and now_unix() - detail_opened_at > DETAIL_TIMEOUT_S:
            close_detail()

        minute = int((now_unix() + tz_offset) // 60)
        if now >= retry_at and (dirty or minute != last_minute):
            last_minute = minute
            dirty = False
            if view == "detail":
                detail_height = draw_detail()
            else:
                draw_screen()
            gc.collect()

        # After the draw, so a tapped card shows before its head to head
        # request blocks the loop; the result sets dirty for the next pass.
        if now >= retry_at:
            poll_h2h()

        # Stepped far more often than the screen so the fades look smooth;
        # it rate-limits itself internally.
        update_leds()

        # A full pass ran clean, so a loop error is no longer current.
        if now >= retry_at and failures.pop("loop", None):
            dirty = True

    except (ApiError, OSError, ValueError, KeyError) as e:
        # Never let a transient failure stop the clock. Back off the work
        # without sleeping, so touch and the LEDs stay responsive.
        failures["loop"] = human_error(e)
        dirty = True
        retry_at = now_unix() + 5
        log("Loop error:", e)

    # Short enough for the LED fades, and everything else in the loop is a
    # cheap "is it time yet?" check.
    time.sleep(0.05)
