"""Offline suite for clash_check.py: is this proposal already in the calendar?

Runs the REAL script as a subprocess against FakeDav, an in-process CalDAV server
holding a few collections. It answers PROPFIND (collection list) and REPORT (every
object, unfiltered — the checker must do its own time matching, so a server that
over-returns cannot make it match the wrong thing).

Every case is either the physio incident of 2026-11-20 or one of the loss paths
reviewed with the owner on 2026-11-26: a skip must never happen where the event is
not genuinely already there.
"""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "scripts", "clash_check.py")


def vevent(uid, start, end=None, summary="Event", location="", extra=""):
    """start/end are iCalendar values: '20261124T080000Z' or '20261120' (all-day)."""
    if len(start) == 8:
        s = f"DTSTART;VALUE=DATE:{start}\r\n" + (f"DTEND;VALUE=DATE:{end}\r\n" if end else "")
    else:
        s = f"DTSTART:{start}\r\n" + (f"DTEND:{end}\r\n" if end else "")
    loc = f"LOCATION:{location}\r\n" if location else ""
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\n{s}SUMMARY:{summary}\r\n{loc}{extra}"
            f"END:VEVENT\r\n")


def ics(*events):
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + "".join(events) + "END:VCALENDAR\r\n"


def write(path, data):
    with open(path, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)


def read(path):
    with open(path) as f:
        return f.read()


class FakeDav:
    def __init__(self):
        self.store = {}   # collection -> {name: text}
        self.down = False
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=""):
                b = body.encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_PROPFIND(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if fake.down:
                    return self._send(503)
                rs = "".join(
                    f"<D:response><D:href>/carrein/{c}/</D:href><D:propstat><D:prop>"
                    f"<D:resourcetype><D:collection/><C:calendar/></D:resourcetype>"
                    f"</D:prop></D:propstat></D:response>" for c in fake.store)
                rs += ("<D:response><D:href>/carrein/</D:href><D:propstat><D:prop>"
                       "<D:resourcetype><D:collection/></D:resourcetype></D:prop>"
                       "</D:propstat></D:response>")
                self._send(207, f'<D:multistatus xmlns:D="DAV:" '
                                f'xmlns:C="urn:ietf:params:xml:ns:caldav">{rs}</D:multistatus>')

            def do_REPORT(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                coll = self.path.strip("/").split("/")[1]
                rs = ""
                for name, text in fake.store.get(coll, {}).items():
                    esc = text.replace("&", "&amp;").replace("<", "&lt;")
                    rs += (f"<D:response><D:href>/carrein/{coll}/{name.replace('@', '%40')}</D:href>"
                           f"<D:propstat><D:prop><D:getetag>\"etag-{name}\"</D:getetag>"
                           f"<C:calendar-data>{esc}</C:calendar-data></D:prop></D:propstat>"
                           f"</D:response>")
                self._send(207, f'<D:multistatus xmlns:D="DAV:" '
                                f'xmlns:C="urn:ietf:params:xml:ns:caldav">{rs}</D:multistatus>')

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}/carrein/"

    def put(self, coll, name, text):
        self.store.setdefault(coll, {})[name] = text


PHYSIO = {"calendar": "general", "title": "Physio with Bertrand", "date": "2026-11-24",
          "end_date": None, "start_time": "16:00", "end_time": None, "all_day": False,
          "timezone": "Asia/Singapore", "recurrence": "none", "location": None,
          "conference": None, "description": None, "alternatives": []}


class ClashTest(unittest.TestCase):
    def setUp(self):
        self.dav = FakeDav()
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.tmp.name, "pending"))
        secret = os.path.join(self.tmp.name, "secret")
        write(secret, "Y2FycmVpbjp4")  # carrein:x
        self.env = {**os.environ, "AFTERIMAGE_DAV_BASE": self.dav.base,
                    "AFTERIMAGE_DAV_SECRET": secret, "AFTERIMAGE_DATA_DIR": self.tmp.name}

    def tearDown(self):
        self.dav.server.shutdown()
        self.dav.server.server_close()
        self.tmp.cleanup()

    def check(self, ev=None, exclude=""):
        ev = {**PHYSIO, **(ev or {})}
        p = subprocess.run([sys.executable, "-I", SCRIPT, "--exclude", exclude],
                           input=json.dumps(ev), capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def pending(self, rid, ev, dup=False):
        d = os.path.join(self.tmp.name, "pending", rid)
        os.makedirs(d)
        with open(os.path.join(d, "proposal.json"), "w") as f:
            json.dump({**PHYSIO, **ev}, f)
        if dup:
            write(os.path.join(d, "duplicate.json"), "{}")

    # --- the incident -------------------------------------------------------------

    def test_physio_already_there_is_a_duplicate(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", "20261124T090000Z",
                                                "Physio with Bertrand")))
        v = self.check()
        self.assertEqual(v["verdict"], "duplicate")
        self.assertEqual(v["existing"][0]["summary"], "Physio with Bertrand")

    def test_nothing_there(self):
        self.assertEqual(self.check()["verdict"], "none")

    def test_renamed_by_the_model_still_a_duplicate(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None,
                                                "Physiotherapy Appointment")))
        self.assertEqual(self.check({"title": "Physio at MoveMed"})["verdict"], "duplicate")

    # --- same start, different thing ------------------------------------------------

    def test_different_title_same_time_is_a_clash_with_replace(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None, "Team call")))
        v = self.check()
        self.assertEqual(v["verdict"], "clash")
        self.assertEqual(v["replace"]["path"], "/carrein/gen/a.ics")
        self.assertEqual(v["replace"]["etag"], '"etag-a.ics"')

    def test_filler_words_do_not_make_a_duplicate(self):
        # "Dinner with Russell" vs "Lunch with Pepe": only "with" in common.
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None, "Lunch with Pepe")))
        self.assertEqual(self.check({"title": "Dinner with Russell"})["verdict"], "clash")

    def test_appointment_alone_does_not_make_a_duplicate(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None, "Dentist appointment")))
        self.assertEqual(self.check({"title": "Physio appointment"})["verdict"], "clash")

    def test_short_prefix_does_not_match(self):
        # "art" must not match "artist": the prefix rule needs four letters.
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None, "Art class")))
        self.assertEqual(self.check({"title": "Artist talk"})["verdict"], "clash")

    def test_two_at_that_time_offers_no_replace(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None, "Team call")))
        self.dav.put("gen", "b.ics", ics(vevent("b", "20261124T080000Z", None, "Lunch")))
        v = self.check()
        self.assertEqual(v["verdict"], "clash")
        self.assertIsNone(v["replace"])
        self.assertEqual(len(v["existing"]), 2)

    def test_different_start_is_not_a_match(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T083000Z", None, "Physio with Bertrand")))
        self.assertEqual(self.check()["verdict"], "none")

    # --- an update, not a duplicate --------------------------------------------------

    def test_different_room_is_an_update(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None,
                                                "Physio with Bertrand", "Room 3")))
        v = self.check({"location": "Room 5"})
        self.assertEqual(v["verdict"], "update")
        self.assertIsNotNone(v["replace"])

    def test_same_place_written_twice_is_still_a_duplicate(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None,
                                                "Physio with Bertrand", "MoveMed, Novena")))
        v = self.check({"location": "MoveMed Clinic\\, 10 Sinaran Dr"})
        self.assertEqual(v["verdict"], "duplicate")

    def test_different_end_is_an_update(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", "20261124T090000Z",
                                                "Physio with Bertrand")))
        self.assertEqual(self.check({"end_time": "17:30"})["verdict"], "update")

    def test_no_end_on_the_proposal_does_not_contradict(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", "20261124T093000Z",
                                                "Physio with Bertrand")))
        self.assertEqual(self.check({"end_time": None})["verdict"], "duplicate")

    # --- review findings, 2026-11-26 ------------------------------------------------------

    def test_generic_word_alone_is_not_a_duplicate(self):
        # Two different people's birthdays on one day share only "birthday".
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261120", "20261121", "Bob's birthday")))
        v = self.check({"title": "Alice's birthday", "date": "2026-11-20", "start_time": None,
                        "all_day": True})
        self.assertEqual(v["verdict"], "clash")

    def test_generic_word_plus_a_name_is_still_a_duplicate(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261203T110000Z", None, "Dinner with Russell")))
        self.assertEqual(self.check({"title": "Russell dinner", "date": "2026-12-03",
                                     "start_time": "19:00"})["verdict"], "duplicate")

    def test_rdate_series_offers_no_replace(self):
        self.dav.put("gen", "r.ics", ics(vevent("r", "20261124T080000Z", None, "Team call",
                                                extra="RDATE:20261201T080000Z,20261208T080000Z\r\n")))
        v = self.check()
        self.assertEqual(v["verdict"], "clash")
        self.assertIsNone(v["replace"])

    def test_timed_span_resent_is_a_duplicate(self):
        # render_ics puts a timed span's end on its LAST day.
        self.dav.put("gen", "s.ics", ics(vevent("s", "20261205T020000Z", "20261206T100000Z",
                                                "Design conference")))
        v = self.check({"title": "Design conference", "date": "2026-12-05", "end_date": "2026-12-06",
                        "start_time": "10:00", "end_time": "18:00"})
        self.assertEqual(v["verdict"], "duplicate")

    # --- timezones ---------------------------------------------------------------------

    def test_same_clock_other_timezone_is_not_a_match(self):
        # 16:00 Seoul is 15:00 Singapore.
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None, "Physio with Bertrand")))
        self.assertEqual(self.check({"timezone": "Asia/Seoul"})["verdict"], "none")

    def test_tzid_written_by_a_client_matches(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T160000", None, "Physio with Bertrand")
                                         .replace("DTSTART:", "DTSTART;TZID=Asia/Singapore:")))
        self.assertEqual(self.check()["verdict"], "duplicate")

    # --- all-day -----------------------------------------------------------------------

    def test_all_day_matches_all_day(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261120", "20261121", "Meetup with Christy",
                                                extra="TRANSP:TRANSPARENT\r\n")))
        v = self.check({"title": "Christy meetup", "date": "2026-11-20", "start_time": None,
                        "all_day": True})
        self.assertEqual(v["verdict"], "duplicate")

    def test_all_day_never_clashes_with_timed(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124", "20261125", "Russell birthday")))
        self.assertEqual(self.check()["verdict"], "none")

    # --- what is ignored ------------------------------------------------------------------

    def test_cancelled_is_ignored(self):
        self.dav.put("gen", "a.ics", ics(vevent("a", "20261124T080000Z", None, "Physio with Bertrand",
                                                extra="STATUS:CANCELLED\r\n")))
        self.assertEqual(self.check()["verdict"], "none")

    def test_unmarked_feed_showing_is_ignored(self):
        self.dav.put("filmhouse", "f.ics", ics(vevent("filmhouse-1@hitome", "20261124T080000Z", None,
                                                      "Perfect Days", extra="TRANSP:TRANSPARENT\r\n")))
        self.assertEqual(self.check()["verdict"], "none")

    def test_marked_feed_showing_counts_but_offers_no_replace(self):
        self.dav.put("filmhouse", "f.ics", ics(vevent("filmhouse-1@hitome", "20261124T080000Z", None,
                                                      "Perfect Days", extra="TRANSP:OPAQUE\r\n")))
        v = self.check()
        self.assertEqual(v["verdict"], "clash")
        self.assertIsNone(v["replace"])

    def test_own_record_is_excluded(self):
        self.dav.put("gen", "me.ics", ics(vevent("me", "20261124T080000Z", None, "Physio with Bertrand")))
        self.assertEqual(self.check(exclude="me,other")["verdict"], "none")

    # --- repeating events ---------------------------------------------------------------

    def test_weekly_series_matches_and_offers_no_replace(self):
        self.dav.put("gen", "s.ics", ics(vevent("s", "20261110T080000Z", "20261110T090000Z",
                                                "Team call", extra="RRULE:FREQ=WEEKLY\r\n")))
        v = self.check()
        self.assertEqual(v["verdict"], "clash")
        self.assertIsNone(v["replace"])
        self.assertTrue(v["existing"][0]["recurring"])

    def test_series_that_ended_does_not_match(self):
        self.dav.put("gen", "s.ics", ics(vevent("s", "20261110T080000Z", None, "Team call",
                                                extra="RRULE:FREQ=WEEKLY;UNTIL=20261118T000000Z\r\n")))
        self.assertEqual(self.check()["verdict"], "none")

    def test_excluded_instance_does_not_match(self):
        self.dav.put("gen", "s.ics", ics(vevent("s", "20261110T080000Z", None, "Team call",
                                                extra="RRULE:FREQ=WEEKLY\r\nEXDATE:20261124T080000Z\r\n")))
        self.assertEqual(self.check()["verdict"], "none")

    def test_yearly_birthday_matches_on_its_date(self):
        self.dav.put("bday", "b.ics", ics(vevent("b", "19901120", "19901121", "Christy Birthday",
                                                 extra="RRULE:FREQ=YEARLY\r\n")))
        v = self.check({"title": "Christy birthday dinner", "date": "2026-11-20",
                        "start_time": None, "all_day": True})
        self.assertEqual(v["verdict"], "duplicate")

    def test_elaborate_rule_is_not_guessed(self):
        self.dav.put("gen", "s.ics", ics(vevent("s", "20261110T080000Z", None, "Team call",
                                                extra="RRULE:FREQ=WEEKLY;BYDAY=TU,TH\r\n")))
        self.assertEqual(self.check()["verdict"], "none")

    # --- pending proposals ----------------------------------------------------------------

    def test_untapped_proposal_is_waiting_not_a_skip(self):
        self.pending("r1", {})
        v = self.check()
        self.assertEqual(v["verdict"], "none")
        self.assertEqual(v["waiting"], ["Physio with Bertrand"])

    def test_skipped_duplicate_record_is_not_waiting(self):
        self.pending("r1", {}, dup=True)
        self.assertEqual(self.check()["waiting"], [])

    def test_sibling_records_are_excluded_from_waiting(self):
        self.pending("r1", {})
        self.assertEqual(self.check(exclude="r1")["waiting"], [])

    # --- failure --------------------------------------------------------------------------

    def test_unreachable_calendar_is_unchecked_not_fatal(self):
        self.dav.down = True
        v = self.check()
        self.assertEqual(v["verdict"], "unchecked")

    def test_malformed_event_is_unchecked_not_fatal(self):
        p = subprocess.run([sys.executable, "-I", SCRIPT], input="{}", capture_output=True,
                           text=True, env=self.env)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(json.loads(p.stdout)["verdict"], "unchecked")


class TriageRunTest(unittest.TestCase):
    """The REAL afterimage.triage.sh, end to end, on one screenshot of four events.

    The model is a fake Messages API (API_URL seam in ai.lib.sh), the calendar is
    FakeDav, and the spool is scratch (AFTERIMAGE_DATA_DIR). Only two things are
    replaced, by sourcing a copy of the triage whose `source` line also defines them:
    notify (written to a file instead of the wire) and capture_base_url (the real one
    reads the root .env). Everything between — the fan-out, the checker, the skip, the
    note, the clash buttons — runs as it does in production.
    """

    def setUp(self):
        import datetime as dt
        self.dav = FakeDav()
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        for d in ("incoming", "pending", "archive"):
            os.makedirs(os.path.join(t, "data", d))
        # A real 1x1 PNG: the triage sniffs the bytes.
        png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                            "1f15c4890000000d49444154789c63000100000500010d0a2db40000000049454e44ae426082")
        write(os.path.join(t, "data", "incoming", "aaaaaaaa-0000-4000-8000-000000000001.png"), png)
        secret = os.path.join(t, "secret")
        write(secret, "Y2FycmVpbjp4")

        day = lambda n: (dt.date.today() + dt.timedelta(days=n))  # noqa: E731
        self.d = {k: day(n) for k, n in (("a", 10), ("b", 12), ("c", 14), ("e", 16))}
        utc = lambda d, hh, mm: f"{d:%Y%m%d}T{hh:02d}{mm:02d}00Z"  # noqa: E731  (SGT-8)
        self.dav.put("gen", "p1.ics", ics(vevent("p1", utc(self.d["a"], 7, 0), None, "Physio with Bertrand")))
        self.dav.put("gen", "p2.ics", ics(vevent("p2", utc(self.d["b"], 6, 30), None, "Physio with Bertrand")))
        self.dav.put("gen", "tc.ics", ics(vevent("tc", utc(self.d["c"], 6, 30), None, "Team call")))

        def event(title, d, hhmm):
            return {**PHYSIO, "title": title, "date": d.isoformat(), "start_time": hhmm}
        reply = {"is_event": True, "needs_human": False, "events_seen": 4, "reason": None,
                 "memory": "Physio schedule with Bertrand.", "events": [
                     event("Physio with Bertrand", self.d["a"], "15:00"),
                     event("Physio with Bertrand", self.d["b"], "14:30"),
                     event("Lunch with Sam", self.d["c"], "14:30"),
                     event("Physio with Bertrand", self.d["e"], "14:30")]}
        body = json.dumps({"id": "msg", "type": "message", "role": "assistant",
                           "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1},
                           "content": [{"type": "text", "text": json.dumps(reply)}]}).encode()

        class Api(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()

        real = os.path.join(os.path.dirname(HERE), "scripts")
        src = read(os.path.join(real, "afterimage.triage.sh"))
        hook = (f'source "{real}/afterimage.lib.sh"\n'
                'capture_base_url() { printf "https://h:1"; }\n'
                'notify() { printf "%s\\x1f%s\\x1f%s\\x1f%s\\x1e" "$1" "$2" "${3:-}" "${4:-}" >> "$NOTIFY_LOG"; }\n'
                'retract() { :; }\n')
        line = 'source "${SELF_DIR}/afterimage.lib.sh"'
        self.assertIn(line, src)
        self.triage = os.path.join(t, "triage.sh")
        write(self.triage, src.replace(line, hook, 1))
        self.log = os.path.join(t, "notify.log")
        self.env = {**os.environ, "AFTERIMAGE_DAV_BASE": self.dav.base, "AFTERIMAGE_DAV_SECRET": secret,
                    "AFTERIMAGE_DATA_DIR": os.path.join(t, "data"), "NOTIFY_LOG": self.log,
                    "API_URL": f"http://127.0.0.1:{self.api.server_port}/v1/messages",
                    "ANTHROPIC_API_KEY": "test", "_AI_MODEL_RESOLVED": "1", "NTFY_DISABLE": "1",
                    "AI_MODEL_STATE": os.path.join(t, "model"),
                    "AI_MODEL_REJECTED_STATE": os.path.join(t, "rejected")}

    def tearDown(self):
        for s in (self.dav.server, self.api):
            s.shutdown()
            s.server_close()
        self.tmp.cleanup()

    def test_one_screenshot_four_events(self):
        p = subprocess.run(["bash", self.triage], capture_output=True, text=True, env=self.env, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        sent = [m.split("\x1f") for m in read(self.log).split("\x1e") if m]
        titles = [m[0] for m in sent]

        # Two duplicates -> ONE note, with the safety net, and no proposal of their own.
        skipped = [m for m in sent if m[0].startswith("Skipped: 2 Events")]
        self.assertEqual(len(skipped), 1, titles)
        self.assertIn("/addall", skipped[0][2])
        self.assertIn("/dropall", skipped[0][2])
        self.assertIn("Physio with Bertrand", skipped[0][1])
        # And says WHAT each one matched (review, 2026-11-26).
        self.assertEqual(skipped[0][1].count("Matches Physio with Bertrand"), 2, skipped[0][1])

        # The clash -> the three-button question, Replace included, and why.
        clash = [m for m in sent if "[Clash]" in m[0]]
        self.assertEqual(len(clash), 1, titles)
        self.assertIn("Lunch with Sam", clash[0][0])
        self.assertIn("/replace", clash[0][2])
        self.assertIn("Keep existing", clash[0][2])
        self.assertIn("Team call", clash[0][1])

        # The new session -> an ordinary proposal.
        plain = [m for m in sent if m[0].startswith("Physio with Bertrand") and "/add," in m[2]
                 and "Keep both" not in m[2]]
        self.assertEqual(len(plain), 1, titles)
        self.assertEqual(len(sent), 3, titles)

        # Nothing is lost: all four events still have a record in pending/, and the
        # two skipped ones form one group the note's buttons can reach.
        pend = os.path.join(self.tmp.name, "data", "pending")
        recs = sorted(os.listdir(pend))
        self.assertEqual(len(recs), 4)
        groups = [json.loads(read(os.path.join(pend, r, "duplicate.json")))
                  for r in recs if os.path.exists(os.path.join(pend, r, "duplicate.json"))]
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0], groups[1])
        self.assertEqual(skipped[0][3], groups[0]["group"])
        for g in groups[0]["ids"]:
            self.assertTrue(os.path.exists(os.path.join(pend, g, "event.ics")), g)


if __name__ == "__main__":
    unittest.main(verbosity=1)
