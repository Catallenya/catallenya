#!/usr/bin/env python3
"""Is this proposed event already in the calendar, or does it clash with something?

Usage: clash_check.py [--exclude ID[,ID...]] < event.json  ->  one JSON verdict on stdout

Called by the triage once per upcoming event, BEFORE its notification is built. It
never fails the triage: anything that goes wrong reading the calendar comes back as
verdict "unchecked", and the caller proposes the event exactly as it would have
before this existed. A missed duplicate costs one extra tap; a missed event costs
the event, so every doubt in here resolves toward proposing.

WHY CODE AND NOT THE MODEL (owner, 2026-11-26). The physio schedule arrived twice, on
Nov 5 and Nov 20, and five of the eight sessions on the second screenshot were
already in the calendar. The memory notes could not have caught it — one 200-char
sentence per screenshot cannot hold eight dates — and the model cannot see the
calendar at all. Whether an event is already there is a question about the
calendar, so this reads the calendar, the same way event_is_past() decides "over"
in code rather than asking the model.

VERDICTS
  none       nothing at that time.
  duplicate  same start, a shared word in the title, and nothing that contradicts it
             (location and end time agree, or one side does not say). The triage
             files it under one "Skipped" note with [Add all anyway] instead of its
             own proposal.
  update     same start and a shared word, but the location or the end time
             differs: probably the same booking with new details. Asked about.
  clash      same start, no shared word: a different thing at the same time. Asked.
  unchecked  the calendar could not be read. Proposed normally, and the
             notification says so.

"Same start" is exact: the same instant for timed events, the same date for all-day
ones, and an all-day event never clashes with a timed one. Times are compared as
INSTANTS, so 19:00 in Seoul does not match 19:00 in Singapore.

WHAT IS LOOKED AT. Every calendar collection under carrein/. CANCELLED events are
ignored. Feed events (Filmhouse, holidays — see radicale/feeds/feeds_sink.py) count
only when marked "going" in hitome: an unmarked Filmhouse showing is a listing, not
a plan, and counting them would make every evening proposal a clash.
TRANSPARENCY IS NOT THE TEST for anything else: render_ics.py writes every all-day
event TRANSP:TRANSPARENT, so ignoring transparent events would ignore every all-day
event afterimage itself added.

REPLACE is offered only when exactly one event is at that time, it does not repeat,
and it is not a feed event. Deleting a repeating event deletes the whole series, and
a feed event would be recreated by the feed next morning. The target is returned with
the ETag read here, so the tap server can refuse if it was edited in between.

Recurring events are expanded here for plain FREQ/INTERVAL/COUNT/UNTIL rules and the
BY* parts a client writes that only restate DTSTART. Anything more elaborate is not
expanded — the series is then simply not matched, which can only cost a duplicate.

CANCELLATIONS (2026-12-15). `clash_check.py --cancelled < cancellations.json` is the
other question: which calendar events does a message like "Sam is away 17 to 22
December, I will cancel those" mean? Every event in the date range sharing a word
with the cancellation, person OR kind, generic words included: each match is asked
about with Remove / Keep, so a wrong guess costs a tap and a missed one leaves a dead
appointment. A repeating or feed event is matched but only reported, for Replace's
reasons. Output: {"remove": [{"event", "target"}], "unmatched": [{"title", "why"}]}.

Env (test seams, never set in production):
  AFTERIMAGE_DAV_BASE    http://host:port/carrein/ — default asks docker for radicale's IP
  AFTERIMAGE_DAV_SECRET  base64(user:password) file — default afterimage/dav-secret
  AFTERIMAGE_DATA_DIR    the spool, for pending/ — default afterimage/data
"""

import argparse
import base64
import datetime as dt
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "radicale", "feeds"))
import feeds_sink as fs  # noqa: E402  (the iCalendar parsing is shared, the writing is not)

DAV_USER = "carrein"
SGT = ZoneInfo("Asia/Singapore")
DEFAULT_TZ = "Asia/Singapore"
# Feed events are recognised by UID, which the feeds sink owns and never changes.
FEED_UID = re.compile(r"^(filmhouse-|sg-holiday-).*@hitome$")
# Words that say nothing about WHICH event this is. Without "appointment", a dentist
# and a physio booked at the same minute would read as one event and the second
# would be filed as a duplicate.
FILLER = {
    "with", "and", "the", "for", "from", "into", "onto", "our", "your", "her", "his",
    "their", "this", "that", "about", "appointment", "appt", "meeting", "session",
    "event", "booking", "reservation", "call", "catch", "up",
}
NS = {"D": "DAV:", "C": "urn:ietf:params:xml:ns:caldav"}
MAX_STEPS = 20000
# Words that name a KIND of occasion rather than WHICH one. They still count toward a
# match, but never alone: "Alice's birthday" and "Bob's birthday" on the same day
# share only "birthday", and filing the second as a duplicate would hide it (found
# in review, 2026-11-26). With nothing else in common the pair is asked about as a
# clash instead, which costs a tap and never an event.
GENERIC = {
    "birthday", "bday", "dinner", "lunch", "breakfast", "brunch", "supper", "coffee",
    "drinks", "party", "class", "lesson", "meetup", "chat", "visit", "trip", "show",
    "concert", "movie", "film", "gig", "date", "wedding", "anniversary", "celebration",
    "workshop", "talk", "dentist", "doctor", "checkup", "review", "interview", "practice",
    "training", "game", "match", "run", "walk", "gym", "flight", "pickup", "delivery",
    "collection", "viewing",
}


def log(msg):
    print(f"clash_check: {msg}", file=sys.stderr, flush=True)


# --- words ----------------------------------------------------------------------

def words(s):
    return {w for w in re.findall(r"\w+", (s or "").lower())
            if len(w) >= 3 and not w.isdigit() and w not in FILLER}


def share_word(a, b, generic=True):
    """A word in common, or one word the start of the other ("physio" and
    "physiotherapy"). The prefix form needs four letters, or "art" would match
    "artist" and "party" alike. With generic=False a GENERIC word does not count,
    which is how TITLES are compared; places compare with every word."""
    for x in words(a):
        for y in words(b):
            short, long_ = (x, y) if len(x) <= len(y) else (y, x)
            if x == y or (len(short) >= 4 and long_.startswith(short)):
                if generic or (x not in GENERIC and y not in GENERIC):
                    return True
    return False


def norm(s):
    return " ".join(re.findall(r"\w+", (s or "").lower()))


def same_place(a, b):
    """Loose on purpose: the model writes one clinic two ways. A side that names no
    place agrees with anything. Otherwise the same words, one inside the other, or a
    shared name with no CONFLICTING numbers — "Room 3" and "Room 5" share "room" but
    are different rooms, while "MoveMed" and "MoveMed Clinic, 10 Sinaran Dr" are one
    place written twice."""
    na, nb = norm(a), norm(b)
    if not na or not nb or na == nb or na in nb or nb in na:
        return True
    if not share_word(a, b):
        return False
    da = set(re.findall(r"\d+", na))
    db = set(re.findall(r"\d+", nb))
    return not da or not db or da == db


# --- the proposed event -----------------------------------------------------------

def zone(name):
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return SGT


def proposed_times(ev):
    """(start, end) the way render_ics.py writes them. end is None when the
    screenshot gave none: a default length was applied, and a guessed end must not
    contradict a real one."""
    d = dt.date.fromisoformat(ev["date"])
    # end_d exactly as render_ics.py computes it: an end_date before the start is
    # ignored. A timed span ends ON its last day, so its end must be built there too,
    # or an exact re-send of a two-day event reads as an "update" of itself.
    last = d
    try:
        if ev.get("end_date") and dt.date.fromisoformat(str(ev["end_date"])) >= d:
            last = dt.date.fromisoformat(str(ev["end_date"]))
    except ValueError:
        pass
    if ev.get("all_day") or not ev.get("start_time"):
        return d, last + dt.timedelta(days=1)
    tz = zone(ev.get("timezone"))
    h, m = (int(x) for x in str(ev["start_time"]).split(":")[:2])
    start = dt.datetime(d.year, d.month, d.day, h, m, tzinfo=tz)
    end = None
    if ev.get("end_time"):
        eh, em = (int(x) for x in str(ev["end_time"]).split(":")[:2])
        end = dt.datetime(last.year, last.month, last.day, eh, em, tzinfo=tz)
        if end <= start and last == d:
            end += dt.timedelta(days=1)
    return start, end


def is_date(t):
    return isinstance(t, dt.date) and not isinstance(t, dt.datetime)


def same_start(a, b):
    if is_date(a) != is_date(b):
        return False
    return fs.instant(a) == fs.instant(b)


# --- the calendar -----------------------------------------------------------------

class Dav:
    def __init__(self):
        base = os.environ.get("AFTERIMAGE_DAV_BASE")
        if not base:
            ip = subprocess.run(
                ["docker", "inspect", "-f",
                 "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", "radicale"],
                check=True, capture_output=True, text=True, timeout=10).stdout.split()[0]
            base = f"http://{ip}:5232/{DAV_USER}/"
        secret = os.environ.get("AFTERIMAGE_DAV_SECRET", os.path.join(REPO, "afterimage", "dav-secret"))
        with open(secret) as f:
            self.auth = f.read().strip()
        self.base = base.rstrip("/") + "/"
        self.root = urllib.parse.urlsplit(self.base)

    def req(self, method, url, body, depth):
        r = urllib.request.Request(url, data=body.encode(), method=method, headers={
            "Authorization": f"Basic {self.auth}", "Depth": depth,
            "Content-Type": "application/xml; charset=utf-8"})
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.read().decode()

    def absolute(self, href):
        return urllib.parse.urlunsplit((self.root.scheme, self.root.netloc, href, "", ""))

    def collections(self):
        xml = self.req("PROPFIND", self.base, """<?xml version="1.0" encoding="utf-8"?>
<D:propfind xmlns:D="DAV:"><D:prop><D:resourcetype/></D:prop></D:propfind>""", "1")
        out = []
        for r in ET.fromstring(xml).iter("{DAV:}response"):
            href = r.findtext("D:href", "", NS)
            if r.find(".//C:calendar", NS) is not None:
                out.append(href)
        return out

    def events(self, collection, lo, hi):
        """[(path, etag, text)] for every object with an instance in [lo, hi)."""
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
 <D:prop><D:getetag/><C:calendar-data/></D:prop>
 <C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">
  <C:time-range start="{lo:%Y%m%dT%H%M%SZ}" end="{hi:%Y%m%dT%H%M%SZ}"/>
 </C:comp-filter></C:comp-filter></C:filter>
</C:calendar-query>"""
        xml = self.req("REPORT", self.absolute(collection), body, "1")
        out = []
        for r in ET.fromstring(xml).iter("{DAV:}response"):
            text = r.findtext(".//C:calendar-data", "", NS)
            if text:
                out.append((urllib.parse.unquote(r.findtext("D:href", "", NS)),
                            r.findtext(".//D:getetag", "", NS), text))
        return out


def vevents(text):
    """Each top-level VEVENT as {NAME: [(params, value), ...]}. Nested components
    (VALARM) are skipped, as in feeds_sink.ServerEvent."""
    out, stack, cur = [], [], None
    for _, line in fs.logical_lines(text):
        up = line.upper()
        if up.startswith("BEGIN:"):
            stack.append(up[6:])
            if stack == ["VCALENDAR", "VEVENT"]:
                cur = {}
            continue
        if up.startswith("END:"):
            if stack == ["VCALENDAR", "VEVENT"] and cur is not None:
                out.append(cur)
                cur = None
            if stack:
                stack.pop()
            continue
        if stack == ["VCALENDAR", "VEVENT"] and cur is not None:
            name, params, value = fs.split_prop(line)
            cur.setdefault(name, []).append((params, value))
    return out


def one(ve, name, default=""):
    return ve[name][0][1] if name in ve else default


def ve_times(ve):
    start = fs.parse_time(*ve["DTSTART"][0])
    if "DTEND" in ve:
        end = fs.parse_time(*ve["DTEND"][0])
    elif "DURATION" in ve:
        end = start + fs.parse_duration(ve["DURATION"][0][1])
    elif is_date(start):
        end = start + dt.timedelta(days=1)
    else:
        end = start
    return start, end


def add_months(t, n):
    y, m = divmod(t.month - 1 + n, 12)
    try:
        return t.replace(year=t.year + y, month=m + 1)
    except ValueError:
        return None  # the 31st in a 30-day month: RFC 5545 skips it


def occurrences(ve, start, lo, hi):
    """Instance starts in [lo, hi); None when the rule is too elaborate to expand
    honestly (the series is then not matched at all)."""
    rule = {}
    for part in one(ve, "RRULE").split(";"):
        k, _, v = part.partition("=")
        if k:
            rule[k.upper()] = v.upper()
    freq = rule.get("FREQ")
    step = {"DAILY": ("d", 1), "WEEKLY": ("d", 7), "MONTHLY": ("m", 1), "YEARLY": ("m", 12)}.get(freq)
    if not step:
        return None
    restating = {
        "BYMONTH": str(start.month), "BYMONTHDAY": str(start.day),
        "BYDAY": ["MO", "TU", "WE", "TH", "FR", "SA", "SU"][start.weekday()],
    }
    for k in rule:
        if k in ("FREQ", "INTERVAL", "COUNT", "UNTIL", "WKST"):
            continue
        if restating.get(k) != rule[k]:
            return None
    interval = int(rule.get("INTERVAL", "1") or 1)
    count = int(rule["COUNT"]) if rule.get("COUNT") else None
    until = fs.instant(fs.parse_time({}, rule["UNTIL"])) if rule.get("UNTIL") else None
    exdates = set()
    for params, value in ve.get("EXDATE", []):
        for v in value.split(","):
            try:
                exdates.add(fs.instant(fs.parse_time(params, v)))
            except ValueError:
                pass

    def key(t):
        return fs.instant(t) if not is_date(t) else t

    def cmp_bound(t):
        # Bounds are UTC datetimes; an all-day start compares by its date.
        return dt.datetime(t.year, t.month, t.day, tzinfo=dt.timezone.utc) if is_date(t) else t

    out, n, i = [], 0, 0
    unit, size = step
    while i < MAX_STEPS:
        t = (start + dt.timedelta(days=size * interval * i)) if unit == "d" \
            else add_months(start, size * interval * i)
        i += 1
        if t is None:
            continue
        if until is not None:
            # UNTIL may be a date or a UTC datetime whatever DTSTART is; compare
            # like with like, by date when either side is one.
            if is_date(t) or is_date(until):
                past = (t if is_date(t) else fs.instant(t).date()) > \
                       (until if is_date(until) else until.date())
            else:
                past = key(t) > until
            if past:
                break
        n += 1
        if count is not None and n > count:
            break
        if cmp_bound(t) >= hi:
            break
        if cmp_bound(t) >= lo and key(t) not in exdates:
            out.append(t)
    return out


def existing(dav, lo, hi, exclude):
    """Every instance in the window, as a dict per calendar event."""
    found = []
    for coll in dav.collections():
        for path, etag, text in dav.events(coll, lo, hi):
            name = path.rsplit("/", 1)[-1]
            if name.removesuffix(".ics") in exclude:
                continue
            ves = vevents(text)
            masters = [v for v in ves if "RECURRENCE-ID" not in v and "DTSTART" in v]
            overrides = [v for v in ves if "RECURRENCE-ID" in v and "DTSTART" in v]
            if not masters and not overrides:
                continue
            # RDATE too: a series of extra dates is one object, so deleting it to
            # Replace one date would delete them all.
            recurring = any("RRULE" in v or "RDATE" in v for v in masters) or bool(overrides)
            moved = {fs.instant(fs.parse_time(*v["RECURRENCE-ID"][0])) for v in overrides}
            for ve in masters + overrides:
                uid = one(ve, "UID")
                if uid in exclude:
                    continue
                if one(ve, "STATUS", "CONFIRMED").upper() == "CANCELLED":
                    continue
                feed = bool(FEED_UID.match(uid))
                # A missing TRANSP counts as marked, as in feeds_sink: OPAQUE is the
                # RFC default and the feed always writes TRANSPARENT itself.
                if feed and one(ve, "TRANSP", "OPAQUE").upper() == "TRANSPARENT":
                    continue
                start, end = ve_times(ve)
                length = end - start
                if "RRULE" in ve and "RECURRENCE-ID" not in ve:
                    starts = occurrences(ve, start, lo, hi)
                    if starts is None:
                        log(f"not expanding {name}: RRULE {one(ve, 'RRULE')}")
                        continue
                    starts = [s for s in starts if fs.instant(s) not in moved]
                else:
                    starts = [start]
                for s in starts:
                    found.append({
                        "path": path, "etag": etag, "summary": fs.ics_unescape(one(ve, "SUMMARY")),
                        "location": fs.ics_unescape(one(ve, "LOCATION")),
                        "start": s, "end": s + length,
                        "recurring": recurring, "feed": feed,
                    })
    return found


# --- pending proposals ------------------------------------------------------------

def waiting(pending_dir, ev, start, exclude):
    """Titles of proposals still on the phone for the same thing. These never cause a
    skip: if that first proposal expires untapped, this one must still be there."""
    out = []
    try:
        names = sorted(os.listdir(pending_dir))
    except OSError:
        return out
    for rid in names:
        rec = os.path.join(pending_dir, rid)
        if rid in exclude or any(os.path.exists(os.path.join(rec, f))
                                 for f in ("duplicate.json", "remove.json")):
            continue
        try:
            with open(os.path.join(rec, "proposal.json")) as f:
                p = json.load(f)
            ps, _ = proposed_times(p)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if same_start(ps, start) and share_word(p.get("title"), ev.get("title"), generic=False):
            out.append(p.get("title") or "Untitled")
    return out


# --- verdict ----------------------------------------------------------------------

def show(t):
    if is_date(t):
        return f"{t:%a %-d %b}"
    return f"{t.astimezone(SGT):%a %-d %b %H:%M}"


def judge(ev, found):
    start, end = proposed_times(ev)
    at = [e for e in found if same_start(e["start"], start)]
    if not at:
        return "none", [], None
    similar = [e for e in at if share_word(e["summary"], ev.get("title"), generic=False)]

    def agrees(e):
        if not same_place(e["location"], ev.get("location")):
            return False
        return end is None or fs.instant(e["end"]) == fs.instant(end)

    if any(agrees(e) for e in similar):
        return "duplicate", [next(e for e in similar if agrees(e))], None
    verdict = "update" if similar else "clash"
    target = None
    if len(at) == 1 and not at[0]["recurring"] and not at[0]["feed"] and at[0]["etag"]:
        target = {"path": at[0]["path"], "etag": at[0]["etag"], "summary": at[0]["summary"]}
    return verdict, (similar + [e for e in at if e not in similar]), target


# --- cancellations ----------------------------------------------------------------

# With no date in the message, only the soonest match inside this many days is offered.
UNDATED_DAYS = 60


def day_range(c, today):
    """(first, last, dated) local dates, or ValueError."""
    lo, hi = c.get("date_from"), c.get("date_to")
    if not lo and not hi:
        return today, today + dt.timedelta(days=UNDATED_DAYS), False
    lo, hi = dt.date.fromisoformat(lo or hi), dt.date.fromisoformat(hi or lo)
    if hi < lo:
        raise ValueError("range ends before it starts")
    return lo, hi, True


def local_days(e):
    """First and last SGT date an instance touches."""
    if is_date(e["start"]):
        return e["start"], max(e["start"], e["end"] - dt.timedelta(days=1))
    start, end = fs.instant(e["start"]), fs.instant(e["end"])
    # An event ending at midnight does not touch the next day.
    last = max(start, end - dt.timedelta(seconds=1))
    return start.astimezone(SGT).date(), last.astimezone(SGT).date()


def as_proposal(e):
    """A calendar event in the proposal's shape, so the triage and the sweep print it
    with the code they already have."""
    first, last = local_days(e)
    timed = not is_date(e["start"])
    clock = lambda t: f"{fs.instant(t).astimezone(SGT):%H:%M}"  # noqa: E731
    return {"calendar": "general", "title": e["summary"] or "Untitled", "date": first.isoformat(),
            "end_date": last.isoformat() if last != first else None,
            "start_time": clock(e["start"]) if timed else None,
            "end_time": clock(e["end"]) if timed and e["end"] != e["start"] else None,
            "all_day": not timed, "timezone": DEFAULT_TZ, "recurrence": "none",
            "location": e["location"] or None, "conference": None, "description": None,
            "confirmed": True, "alternatives": []}


def cancelled(items, dav, now):
    remove, unmatched, seen = [], [], set()
    today = now.astimezone(SGT).date()

    def miss(c, why):
        unmatched.append({"title": c.get("title") or "Untitled", "why": why})

    for c in items:
        try:
            first, last, dated = day_range(c, today)
        except (ValueError, TypeError):
            miss(c, "Its dates could not be read")
            continue
        span = show(first) + (f" to {show(last)}" if last != first else "")
        lo = dt.datetime(first.year, first.month, first.day, tzinfo=dt.timezone.utc) - dt.timedelta(days=1)
        hi = dt.datetime(last.year, last.month, last.day, tzinfo=dt.timezone.utc) + dt.timedelta(days=2)
        try:
            found = existing(dav(), lo, hi, set())
        except Exception as e:  # noqa: BLE001 — reported, never fatal
            log(f"calendar unreadable: {e}")
            miss(c, "Your calendar could not be read")
            continue
        wanted = " ".join([c.get("title") or ""] + [k for k in c.get("keywords") or [] if isinstance(k, str)])
        hits = []
        for e in found:
            a, b = local_days(e)
            over = b < today if is_date(e["start"]) else fs.instant(e["end"]) < now
            if a <= last and b >= first and not over and share_word(e["summary"], wanted):
                hits.append(e)
        hits.sort(key=lambda e: (local_days(e)[0], str(as_proposal(e)["start_time"] or "")))
        if c.get("start_time"):
            # A stated time narrows, and never empties: the calendar may be the one
            # that has it wrong.
            hits = [e for e in hits if as_proposal(e)["start_time"] == c["start_time"]] or hits
        if not dated:
            hits = hits[:1]
        if not hits:
            miss(c, f"No matching event found, {span}" if dated else "No matching event found")
            continue
        for e in hits:
            key = (e["path"], str(e["start"]))
            if key in seen:
                continue
            seen.add(key)
            blocked = ("It repeats, so remove that date yourself" if e["recurring"] else
                       "It comes from a calendar feed, so it cannot be removed here" if e["feed"] else
                       None if e["etag"] else "It could not be read fully")
            if blocked:
                unmatched.append({"title": f"{e['summary'] or 'Untitled'}, {show(e['start'])}", "why": blocked})
            else:
                remove.append({"event": as_proposal(e), "target": {
                    "path": e["path"], "etag": e["etag"], "summary": e["summary"]}})
    return {"remove": remove, "unmatched": unmatched}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exclude", default="")
    ap.add_argument("--cancelled", action="store_true")
    args = ap.parse_args()
    if args.cancelled:
        # Not under the catch-all below: a crash here exits non-zero, and the triage
        # reports every cancellation as unread rather than as a verdict.
        print(json.dumps(cancelled(json.load(sys.stdin), Dav, dt.datetime.now(dt.timezone.utc))))
        return
    exclude = {x for x in args.exclude.split(",") if x}
    ev = json.load(sys.stdin)

    start, _ = proposed_times(ev)
    data = os.environ.get("AFTERIMAGE_DATA_DIR", os.path.join(REPO, "afterimage", "data"))
    out = {"verdict": "none", "existing": [], "replace": None,
           "waiting": waiting(os.path.join(data, "pending"), ev, start, exclude), "error": None}

    # One day either side, in UTC, catches every instance that could share the start
    # whatever timezone either side was written in.
    day = start if is_date(start) else start.astimezone(dt.timezone.utc).date()
    lo = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc) - dt.timedelta(days=1)
    hi = lo + dt.timedelta(days=3)
    try:
        found = existing(Dav(), lo, hi, exclude)
    except Exception as e:  # noqa: BLE001 — any failure is "could not check", never fatal
        log(f"calendar unreadable: {e}")
        out.update(verdict="unchecked", error=str(e)[:200])
        print(json.dumps(out))
        return
    verdict, matches, target = judge(ev, found)
    out.update(verdict=verdict, replace=target, existing=[
        {"summary": e["summary"] or "Untitled", "when": show(e["start"]),
         "recurring": e["recurring"], "feed": e["feed"]} for e in matches])
    print(json.dumps(out))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        if "--cancelled" in sys.argv:
            raise
        # A malformed event is the triage's to reject, not ours: say unchecked and
        # let the proposal go out.
        log(f"could not judge: {e}")
        print(json.dumps({"verdict": "unchecked", "existing": [], "replace": None,
                          "waiting": [], "error": str(e)[:200]}))
