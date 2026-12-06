"""Check every scene's geometry: nothing off-screen, overflowing or overlapping."""
import os
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
import sys
import preview          # builds the scenes and leaves them in preview.scenes
from preview import text_width

W = H = 480
MARGIN = preview.fs.MARGIN
fails = []


def check(name, cond, detail=""):
    if not cond:
        fails.append(f"{name}{(': ' + detail) if detail else ''}")


# A text's ink box above and below its baseline. Roboto Medium keeps its loose
# 0.80/0.22 em; the heavy face has only capitals, digits and punctuation, so
# its box is the real outline extent from the .af file, which is what the board draws.
HEAVY = preview.fs.HEAVY_FONT
_ys = [py for _adv, contours in preview.FONTS[HEAVY].values() for c in contours for _px, py in c]
HEAVY_UP, HEAVY_DOWN = -min(_ys) / 128.0, max(_ys) / 128.0


def ink_box(t, x, y, size, font):
    up, down = (HEAVY_UP, HEAVY_DOWN) if font == HEAVY else (0.80, 0.22)
    return (t, x, y - size * up, x + text_width(t, size, font), y + size * down)


DASHBOARD = [(n, o) for n, o in preview.scenes if not n.startswith("Detail")]
DETAIL = [(n, o) for n, o in preview.scenes if n.startswith("Detail")]

for name, ops in DASHBOARD:
    texts = [o for o in ops if o[0] == "text"]
    shapes = [o for o in ops if o[0] == "shape" and o[1] is not None]

    check(f"[{name}] draws something", len(texts) > 3, f"{len(texts)} strings")

    for _, t, x, y, size, _pen, font in texts:
        w = text_width(t, size, font)
        check(f"[{name}] '{t}' starts on screen", x >= 0, f"x={x}")
        check(f"[{name}] '{t}' fits horizontally", x + w <= W - 4,
              f"x={x:.0f} w={w:.0f} right={x + w:.0f}")
        check(f"[{name}] '{t}' baseline on screen", size <= y <= H,
              f"y={y}")
        check(f"[{name}] '{t}' not clipped at bottom", y <= H - 2, f"y={y}")

    for _, shape, _pen in shapes:
        if shape[0] == "rect":
            _, x, y, w, h, _r = shape
            check(f"[{name}] rect in bounds", x >= 0 and y >= 0 and x + w <= W and y + h <= H,
                  f"{x},{y} {w}x{h}")
        else:
            _, x, y, r = shape
            check(f"[{name}] circle in bounds",
                  x - r >= 0 and y - r >= 0 and x + r <= W and y + r <= H, f"{x},{y} r{r}")

    # Panels (the rounded cards) must not overlap one another.
    cards = sorted([s[1] for s in shapes if s[1][0] == "rect" and s[1][3] > 300],
                   key=lambda s: s[2])
    for a, b in zip(cards, cards[1:]):
        a_bottom = a[2] + a[4]
        check(f"[{name}] cards do not overlap", b[2] >= a_bottom - 0.01,
              f"card at y={a[2]} h={a[4]} vs next at y={b[2]}")

    # Every text must sit inside some card, or in the header strip above them.
    top_card = min((c[2] for c in cards), default=H)
    for _, t, _x, y, size, _pen, _font in texts:
        inside = any(c[2] - size <= y <= c[2] + c[4] + 2 for c in cards)
        check(f"[{name}] '{t}' is inside a panel or the header",
              inside or y <= top_card, f"y={y}, first card at {top_card}")

    # No string may sit on top of another, on the home screen either.
    boxes = [ink_box(t, x, y, size, font) for _, t, x, y, size, _pen, font in texts]
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            a_t, a_x0, a_y0, a_x1, a_y1 = boxes[i]
            b_t, b_x0, b_y0, b_x1, b_y1 = boxes[j]
            check(f"[{name}] '{a_t}' and '{b_t}' do not overlap",
                  not (a_x0 < b_x1 and b_x0 < a_x1 and a_y0 < b_y1 and b_y0 < a_y1),
                  f"'{a_t}' y{a_y0:.0f}-{a_y1:.0f} vs '{b_t}' y{b_y0:.0f}-{b_y1:.0f}")

    print(f"  {name}: {len(texts)} strings, {len(cards)} cards, "
          f"bottom edge {max((c[2] + c[4]) for c in cards) if cards else 0:.0f}")

# --- detail views ------------------------------------------------------------
# These scroll, so content may legitimately run past the bottom of the screen;
# what must hold is that nothing spills sideways and the back control is there.
for name, ops in DETAIL:
    texts = [o for o in ops if o[0] == "text"]
    shapes = [o for o in ops if o[0] == "shape" and o[1] is not None]
    labels = [o[1] for o in texts]

    check(f"[{name}] has a back control", "Back" in labels, str(labels[:4]))
    check(f"[{name}] draws content", len(texts) > 6, f"{len(texts)} strings")

    for _, t, x, y, size, _pen, font in texts:
        w = text_width(t, size, font)
        check(f"[{name}] '{t}' starts on screen", x >= 0, f"x={x}")
        check(f"[{name}] '{t}' fits horizontally", x + w <= W - 2,
              f"x={x:.0f} right={x + w:.0f}")
        check(f"[{name}] '{t}' not above the screen", y >= 0, f"y={y}")

    for _, shape, _pen in shapes:
        if shape[0] == "circle":
            _, x, y, r = shape
            check(f"[{name}] goal dot on screen", 0 <= x - r and x + r <= W,
                  f"x={x} r={r}")
        else:
            _, x, y, w, h, _r = shape
            check(f"[{name}] panel within the width", x >= 0 and x + w <= W,
                  f"x={x} w={w}")

    # The back bar has to sit on top of whatever scrolled underneath it.
    back_index = next(i for i, o in enumerate(ops) if o[0] == "text" and o[1] == "Back")
    body_after = [o for o in ops[back_index:] if o[0] == "text" and o[1] not in ("<", "Back")]
    check(f"[{name}] back bar drawn last",
          all(o[3] <= preview.fs.DETAIL_TOP + 4 for o in body_after), str(body_after[:2]))

    # Nothing may sit on top of anything else. This is the check that was
    # missing when "Goalless" landed on the HALF TIME marker.
    boxes = []
    for _, t, x, y, size, _pen, font in texts:
        boxes.append(ink_box(t, x, y, size, font))
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            a_t, a_x0, a_y0, a_x1, a_y1 = boxes[i]
            b_t, b_x0, b_y0, b_x1, b_y1 = boxes[j]
            overlap_x = a_x0 < b_x1 and b_x0 < a_x1
            overlap_y = a_y0 < b_y1 and b_y0 < a_y1
            check(f"[{name}] '{a_t}' and '{b_t}' do not overlap",
                  not (overlap_x and overlap_y),
                  f"'{a_t}' y{a_y0:.0f}-{a_y1:.0f} vs '{b_t}' y{b_y0:.0f}-{b_y1:.0f}")

    # Goal dots must not land on a label either.
    for _, shape, _pen in shapes:
        if shape[0] != "circle" or shape[3] != preview.fs.GOAL_DOT:
            continue
        _, cx, cy, r = shape
        for t, x0, y0, x1, y1 in boxes:
            if x0 < cx + r and cx - r < x1 and y0 < cy + r and cy - r < y1:
                fails.append(f"[{name}] goal dot overlaps '{t}' at {cx},{cy}")

    # A scrollbar iff the content genuinely runs past the bottom.
    fs = preview.fs
    bars = [o[1] for o in shapes if o[1][0] == "rect" and o[1][3] == fs.SCROLLBAR_W]
    height = preview.content_heights[name]
    if fs.scroll_overflow(height):
        check(f"[{name}] shows a scrollbar", len(bars) == 2, f"{len(bars)} parts")
        for _rect, bx, by, bw, bh, _r in bars:
            check(f"[{name}] scrollbar on screen",
                  bx + bw <= W and by >= fs.DETAIL_TOP and by + bh <= H,
                  f"{bx},{by} {bw}x{bh}")
        track, thumb = bars[0], bars[1]
        check(f"[{name}] thumb sits inside the track",
              thumb[2] >= track[2] and thumb[2] + thumb[4] <= track[2] + track[4],
              f"thumb {thumb[2]}+{thumb[4]} track {track[2]}+{track[4]}")
        check(f"[{name}] thumb shorter than the track", thumb[4] < track[4],
              f"{thumb[4]} vs {track[4]}")
    else:
        check(f"[{name}] no scrollbar when it fits", not bars, f"{len(bars)} parts")

    dots = sum(1 for o in shapes if o[1][0] == "circle" and o[1][3] == fs.GOAL_DOT)
    print(f"  {name}: {len(texts)} strings, {dots} goal dots, "
          f"{'scrolls' if fs.scroll_overflow(height) else 'fits'}")

# The timeline must show exactly one dot per goal. Only circles of the goal
# dot's radius count: the ticket's perforation notches are circles too.
def goal_dots(ops):
    return sum(1 for o in ops if o[0] == "shape" and o[1] and o[1][0] == "circle"
               and o[1][3] == preview.fs.GOAL_DOT)


detail_by_name = dict(DETAIL)
played = detail_by_name["Detail: finished match"]
dots = goal_dots(played)
check("finished 5-3 draws eight dots", dots == 8, str(dots))

live = detail_by_name["Detail: live match"]
dots = goal_dots(live)
check("live 2-1 draws three dots", dots == 3, str(dots))

goalless = detail_by_name["Detail: goalless"]
dots = goal_dots(goalless)
check("goalless draws no dots", dots == 0, str(dots))
check("goalless says so",
      any(o[0] == "text" and o[1] == "Goalless" for o in goalless))
check("no meetings says so",
      any(o[0] == "text" and "No previous meetings" in o[1] for o in goalless))

upcoming_detail = detail_by_name["Detail: upcoming fixture"]
labels = [o[1] for o in upcoming_detail if o[0] == "text"]
check("upcoming has no timeline", "KICK OFF" not in labels, str(labels[:6]))
check("upcoming shows head to head", any(t.startswith("HEAD TO HEAD") for t in labels))
check("head to head names the club", any("MAN CITY" in t for t in labels))

# The scene-specific expectations.
by_name = dict(preview.scenes)


def strings(scene):
    return [o[1] for o in by_name[scene] if o[0] == "text"]


up = strings("Upcoming only")
check("upcoming lists five matches", sum(1 for s in up if s.startswith(("vs ", "at "))) == 5,
      str([s for s in up if s.startswith(("vs ", "at "))]))
# The ticket's countdown: six calendar days to the next match.
check("upcoming shows a countdown", "KICK OFF IN" in up and "6" in up and "DAYS" in up, str(up))
check("upcoming says home or away", "HOME" in up, str(up))

tonight = strings("Upcoming tonight")
check("tonight leads with the kick off time", "TONIGHT" in tonight and "20:00" in tonight,
      str(tonight))
check("tonight still counts down", any(s.startswith("Kick off in ") for s in tonight),
      str(tonight))

live = strings("Live match")
check("live shows the minute", "67'" in live, str(live[:8]))
check("live lists four more", sum(1 for s in live if s.startswith(("vs ", "at "))) == 4,
      str([s for s in live if s.startswith(("vs ", "at "))]))
check("live is labelled in words", "LIVE" in live, str(live[:8]))
check("live shows the half time score", "HALF TIME  1 - 1" in live, str(live))
check("live shows both scores", live.count("2") >= 1 and live.count("1") >= 1)

ht = strings("Half time")
check("half time badge", "HALF TIME" in ht, str(ht[:8]))

stale = strings("Live, score 12 min old")
check("a stale score says how old it is", "12 MIN OLD" in stale, str(stale))
check("a stale score keeps its minute", "67'" in stale, str(stale))

check("no fixtures says so", "NO FIXTURES" in strings("No fixtures"))

err = strings("Fetch error")
check("the error says since when", "! Offline since 11:25 - retrying" in err, str(err[:3]))

fin = strings("Finished (held 24h)")
check("finished badge", "FULL TIME" in fin, str(fin[:8]))
check("finished lists four more", sum(1 for s in fin if s.startswith(("vs ", "at "))) == 4,
      str([s for s in fin if s.startswith(("vs ", "at "))]))
empty = strings("No fixtures")
check("no fixtures names the club", "MANCHESTER CITY" in empty, str(empty))
check("no fixtures says when it looks again", "CHECKS AGAIN" in empty and "19:00" in empty,
      str(empty))

check("first boot says matches can be tapped",
      "Tap a match for details" in strings("First boot, tap hint"))
check("the tap hint goes once a match has been opened",
      "Tap a match for details" not in up, str(up[:4]))

two = strings("Two clubs followed")
check("two clubs: the ticket names whose match it is", "MAN CITY - PREMIER LEAGUE" in two,
      str(two[:6]))
check("two clubs: every row names whose match it is",
      sum(1 for s in two if s.startswith(("Man City - ", "Dortmund - "))) == 4, str(two))
check("one club: no club name in front of the competition",
      not any(s.startswith("Man City - ") for s in up), str(up))

red = strings("Red club, 12-hour clock")
check("12-hour countdown splits the time from PM", "7:45" in red and "PM" in red, str(red))
check("12-hour list times keep a space before PM", "10:00 PM" in red, str(red))
# The widest 12-hour kick off must fit the ticket body too, unit and gap included.
widest = text_width("10:45", 100, HEAVY) + 16 + text_width("PM", 36, HEAVY)
check("'10:45 PM' fits the countdown", widest <= preview.fs.BODY_RIGHT - preview.fs.BODY_X + 2,
      f"{widest:.0f}")

big = strings("Two-digit score, long name")
check("a two-digit score is drawn", "10" in big, str(big))
check("a long name is trimmed with three dots",
      any(s.startswith("Borussia") and s.endswith("...") for s in big), str(big))

# fit_text must actually shorten a name that cannot fit.
preview.fs.font(20)
long_name = "vs Borussia Monchengladbach & Co"
fitted = preview.fs.fit_text(long_name, 150)
check("fit_text truncates", len(fitted) < len(long_name) and fitted.endswith("..."), fitted)
# fit_text promises what measure_text reports, so check with the same measure.
check("fit_text result fits", preview.exact_width(fitted, 20) <= 150,
      str(preview.exact_width(fitted, 20)))
check("fit_text leaves short text alone", preview.fs.fit_text("vs Inter", 150) == "vs Inter")

# --- badges ------------------------------------------------------------------
for name, ops in DASHBOARD:
    drawn = [o for o in ops if o[0] == "badge"]
    cards = sorted([s[1] for s in ops if s[0] == "shape" and s[1] and s[1][0] == "rect"
                    and s[1][3] > 300], key=lambda s: s[2])
    if name == "Badges still loading":
        check("[loading] falls back to initials, no badges drawn", len(drawn) == 0,
              f"{len(drawn)} badges")
        labels = [o[1] for o in ops if o[0] == "text"]
        check("[loading] initials are shown",
              sum(1 for s in labels if 1 <= len(s) <= 3 and s.isupper()) >= 5,
              str([s for s in labels if 1 <= len(s) <= 3]))
        continue
    # The score ticket shows both crests, the upcoming ticket the opponent's;
    # four list rows below either.
    expected = {"No fixtures": 0, "Upcoming only": 5, "Upcoming tonight": 5,
                "Fetch error": 5, "First boot, tap hint": 5, "Two clubs followed": 5,
                "Yellow club, live": 5, "Red club, 12-hour clock": 5}.get(name, 6)
    check(f"[{name}] every slot has a badge", len(drawn) == expected,
          f"{len(drawn)} badges, expected {expected}")

    for _, tag, bx, by in drawn:
        team_id, box = (int(v) for v in tag.strip().split(":")[1:])
        bw, bh = preview.BadgeCache(box, preview.fs.PANEL_RGB).size_of(team_id)
        check(f"[{name}] badge {team_id} on screen",
              bx >= 0 and by >= 0 and bx + bw <= W and by + bh <= H, f"{bx},{by} {bw}x{bh}")
        check(f"[{name}] badge {team_id} within its box", bw <= box and bh <= box,
              f"{bw}x{bh} in {box}")
        inside = any(c[1] <= bx and c[2] <= by and bx + bw <= c[1] + c[3]
                     and by + bh <= c[2] + c[4] for c in cards)
        check(f"[{name}] badge {team_id} sits inside a card", inside, f"at {bx},{by}")

    # No badge may overlap the text that follows it.
    for _, _tag, bx, by in drawn:
        for _, t, tx, ty, _size, _pen, _font in [o for o in ops if o[0] == "text"]:
            if by <= ty <= by + 36 and tx < bx + 36 and tx >= bx:
                fails.append(f"[{name}] text '{t}' overlaps a badge at {bx},{by}")

print()
if fails:
    print(f"FAILED ({len(fails)}):")
    seen = set()
    for f in fails:
        if f not in seen:
            seen.add(f)
            print("  -", f)
    sys.exit(1)
print("Layout checks passed.")
