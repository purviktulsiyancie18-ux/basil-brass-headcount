"""End-to-end and edge-case tests. Run: .venv/bin/python -m unittest discover -s tests -v"""
import io
import random
import sys
import unittest
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app  # noqa: E402
import engine  # noqa: E402
import llm  # noqa: E402

_prev = None


def setUpModule():  # system tests check the pipeline, not the model; reader quality lives in evals/
    global _prev
    _prev = llm.set_enabled(False)


def tearDownModule():
    llm.set_enabled(_prev)

HDR_G = ["guest_id", "name", "email", "vip"]
HDR_E = ["event_id", "event_name", "venue_capacity", "host_email", "reminder_gap_minutes", "rsvp_window_minutes"]
EVENT = ["EV-01", "Annual Client Dinner", 60, "host@example.com", 15, 45]


def xlsx(guests=None, event=None, gname="Guests", ename="Event", ghdr=HDR_G, ehdr=HDR_E, drop=()):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    if "guests" not in drop:
        ws = wb.create_sheet(gname)
        ws.append(ghdr)
        for g in guests if guests is not None else [["G001", "Neha Joshi", "neha.joshi@example.com", "Yes"]]:
            ws.append(g)
    if "event" not in drop:
        ws = wb.create_sheet(ename)
        ws.append(ehdr)
        if event is not False:
            ws.append(event or EVENT)
    if not wb.worksheets:
        wb.create_sheet("Other")
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def guests(n, vip=()):
    return [[f"G{i:03d}", f"Guest {i}", f"g{i}@example.com", "Yes" if i in vip else "No"] for i in range(1, n + 1)]


def ev(cap=60, gap=15, win=45, eid="EV-01"):
    return [eid, "Annual Client Dinner", cap, "host@example.com", gap, win]


def mails(out, kind=None, to=None):
    return [m for m in out["outbox"] if (kind is None or m["kind"] == kind) and (to is None or m["to"] == to)]


def final(out):
    f = [m for m in out["outbox"] if m["subject"].endswith("Final headcount")]
    assert len(f) == 1, f
    body = f[0]["body"]
    lines = {l.split(" | ")[0]: (l.split(" | ")[1], int(l.split(" | ")[2])) for l in body.splitlines() if l.count(" | ") == 2}
    return lines, body


class Sample(unittest.TestCase):
    def test_provided_template_runs(self):
        out = app.simulate((ROOT / "sample.xlsx").read_bytes(),
                           [{"at": 5, "from": "neha.joshi@example.com", "text": "Yes, will bring my wife. She's vegetarian."}])
        lines, body = final(out)
        self.assertEqual(lines, {"G001": ("ATTENDING", 2)})
        self.assertIn("Total headcount: 2", body)
        self.assertIn("vegetarian: 1", body)
        self.assertIn("G001 | ATTENDING | 2", body.splitlines())

    def test_provided_template_vip_silent(self):
        out = app.simulate((ROOT / "sample.xlsx").read_bytes())
        lines, body = final(out)
        self.assertEqual(lines["G001"], ("NO_REPLY", 0))
        esc = mails(out, "escalation")
        self.assertEqual([m["subject"] for m in esc], ["[EV-01] ESCALATION [G001]"])
        self.assertEqual(esc[0]["to"], "host@example.com")
        self.assertLessEqual(out["outbox"].index(esc[0]), out["outbox"].index(mails(out, "final")[0]))


class Flow(unittest.TestCase):
    def test_reminders_max_two_then_stop(self):
        out = app.simulate(xlsx(guests(1), ev(gap=10, win=100)))
        self.assertEqual([m["at"] for m in mails(out, "reminder")], [10, 20])

    def test_reminder_not_after_close(self):
        out = app.simulate(xlsx(guests(1), ev(gap=30, win=45)))
        self.assertEqual(len(mails(out, "reminder")), 1)
        out = app.simulate(xlsx(guests(1), ev(gap=50, win=45)))
        self.assertEqual(len(mails(out, "reminder")), 0)
        self.assertTrue(any("no reminders" in w for w in out["warnings"]))

    def test_replied_guest_gets_no_reminder(self):
        out = app.simulate(xlsx(guests(2)), [{"at": 1, "from": "g1@example.com", "text": "yes"}])
        self.assertEqual({m["to"] for m in mails(out, "reminder")}, {"g2@example.com"})

    def test_declined_never_emailed_again(self):
        out = app.simulate(xlsx(guests(2), ev(cap=1)), [
            {"at": 1, "from": "g1@example.com", "text": "Sorry, can't make it"},
            {"at": 2, "from": "g1@example.com", "text": "maybe actually?"},
            {"at": 3, "from": "g2@example.com", "text": "Yes"}])
        self.assertEqual([m["kind"] for m in mails(out, to="g1@example.com")], ["invite"])
        self.assertEqual(final(out)[0]["G001"], ("DECLINED", 0))

    def test_optout_never_emailed_again(self):
        out = app.simulate(xlsx(guests(1)), [{"at": 1, "from": "g1@example.com", "text": "Please stop emailing me"}])
        self.assertEqual([m["kind"] for m in mails(out, to="g1@example.com")], ["invite"])
        self.assertEqual(final(out)[0]["G001"], ("DECLINED", 0))

    def test_yes_with_optout_attends_but_gets_no_mail(self):
        out = app.simulate(xlsx(guests(2), ev(cap=1)), [
            {"at": 1, "from": "g2@example.com", "text": "Yes"},
            {"at": 2, "from": "g1@example.com", "text": "Yes I'll come, stop sending me emails"}])
        self.assertEqual(final(out)[0]["G001"], ("WAITLISTED", 0))
        self.assertEqual([m["kind"] for m in mails(out, to="g1@example.com")], ["invite"])

    def test_maybe_then_yes(self):
        out = app.simulate(xlsx(guests(1)), [
            {"at": 1, "from": "g1@example.com", "text": "maybe, let me check"},
            {"at": 20, "from": "g1@example.com", "text": "Yes, with my wife"}])
        self.assertEqual(len(mails(out, "clarify")), 1)
        self.assertEqual(len(mails(out, "reminder")), 0)
        self.assertEqual(final(out)[0]["G001"], ("ATTENDING", 2))

    def test_maybe_twice_counts_not_attending_one_clarify_only(self):
        out = app.simulate(xlsx(guests(1)), [
            {"at": 1, "from": "g1@example.com", "text": "maybe"},
            {"at": 5, "from": "g1@example.com", "text": "still not sure"},
            {"at": 6, "from": "g1@example.com", "text": "hmm"}])
        self.assertEqual(len(mails(out, "clarify")), 1)
        self.assertEqual(final(out)[0]["G001"], (engine.UNCLEAR_STATUS, 0))
        self.assertIn("unclear", final(out)[1])

    def test_maybe_no_answer_to_clarify(self):
        out = app.simulate(xlsx(guests(1)), [{"at": 1, "from": "g1@example.com", "text": "maybe"}])
        self.assertEqual(final(out)[0]["G001"], (engine.UNCLEAR_STATUS, 0))

    def test_dietary_followup_after_yes(self):
        out = app.simulate(xlsx(guests(1)), [
            {"at": 1, "from": "g1@example.com", "text": "Yes, bringing my wife"},
            {"at": 2, "from": "g1@example.com", "text": "Forgot to say, my wife is vegan"}])
        lines, body = final(out)
        self.assertEqual(lines["G001"], ("ATTENDING", 2))
        self.assertIn("vegan: 1", body)
        self.assertEqual(len(mails(out, "clarify")), 0)

    def test_change_of_mind_yes_to_no(self):
        out = app.simulate(xlsx(guests(1)), [
            {"at": 1, "from": "g1@example.com", "text": "Yes, vegetarian"},
            {"at": 9, "from": "g1@example.com", "text": "Sorry, can't make it after all"}])
        lines, body = final(out)
        self.assertEqual(lines["G001"], ("DECLINED", 0))
        self.assertNotIn("vegetarian", body)

    def test_unknown_sender_and_late_reply_ignored(self):
        out = app.simulate(xlsx(guests(1)), [
            {"at": 1, "from": "stranger@evil.com", "text": "yes +3"},
            {"at": 50, "from": "g1@example.com", "text": "yes"}])
        self.assertEqual(final(out)[0]["G001"], ("NO_REPLY", 0))
        self.assertTrue(any(l.get("ignored") == "unknown sender" for l in out["log"]))
        self.assertTrue(any(l.get("ignored") == "after close" for l in out["log"]))

    def test_sender_formats(self):
        out = app.simulate(xlsx(guests(3)), [
            {"at": 1, "from": "Guest One <G1@Example.COM>", "text": "yes"},
            {"at": 1, "guest_id": "g002", "text": "yes"},
            {"at": "2", "email": " g3@example.com ", "body": "yes"}])
        self.assertEqual({k: v[0] for k, v in final(out)[0].items()}, {"G001": "ATTENDING", "G002": "ATTENDING", "G003": "ATTENDING"})


class Capacity(unittest.TestCase):
    def test_vip_beats_earlier_reply(self):
        out = app.simulate(xlsx(guests(3, vip={3}), ev(cap=3)), [
            {"at": 1, "from": "g1@example.com", "text": "yes with my wife"},
            {"at": 2, "from": "g2@example.com", "text": "yes"},
            {"at": 30, "from": "g3@example.com", "text": "yes, plus one"}])
        lines, body = final(out)
        self.assertEqual(lines, {"G003": ("ATTENDING", 2), "G002": ("ATTENDING", 1), "G001": ("WAITLISTED", 0)})
        self.assertIn("Total headcount: 3", body)
        w = mails(out, "waitlist")
        self.assertEqual([m["to"] for m in w], ["g1@example.com"])
        self.assertIn("WAITLIST", w[0]["body"])

    def test_reply_order_and_party_not_split(self):
        out = app.simulate(xlsx(guests(3), ev(cap=3)), [
            {"at": 1, "from": "g2@example.com", "text": "yes"},
            {"at": 2, "from": "g1@example.com", "text": "yes, family of 3"},
            {"at": 3, "from": "g3@example.com", "text": "yes"}])
        lines, _ = final(out)
        self.assertEqual(lines, {"G001": ("WAITLISTED", 0), "G002": ("ATTENDING", 1), "G003": ("ATTENDING", 1)})

    def test_vips_alone_exceed_capacity(self):
        out = app.simulate(xlsx(guests(3, vip={1, 2, 3}), ev(cap=2)),
                           [{"at": i, "from": f"g{i}@example.com", "text": "yes"} for i in (3, 1, 2)])
        lines, body = final(out)
        self.assertEqual(lines["G003"], ("WAITLISTED", 0))
        self.assertIn("Total headcount: 2", body)

    def test_dietary_only_counts_seated(self):
        out = app.simulate(xlsx(guests(2), ev(cap=1)), [
            {"at": 1, "from": "g1@example.com", "text": "yes, vegan"},
            {"at": 2, "from": "g2@example.com", "text": "yes, jain"}])
        body = final(out)[1]
        self.assertIn("vegan: 1", body)
        self.assertNotIn("jain", body)

    def test_exact_fill(self):
        out = app.simulate(xlsx(guests(2), ev(cap=4)), [
            {"at": 1, "from": "g1@example.com", "text": "yes +1"},
            {"at": 2, "from": "g2@example.com", "text": "yes +1"}])
        self.assertIn("Total headcount: 4", final(out)[1])
        self.assertEqual(mails(out, "waitlist"), [])


class HostLoop(unittest.TestCase):
    def setUp(self):
        engine.FEEDBACK = Path(app.__file__).parent / "feedback" / "test_corrections.jsonl"

    def tearDown(self):
        if engine.FEEDBACK.exists():
            engine.FEEDBACK.unlink()

    def test_host_seats_escalated_vip(self):
        e, _ = app.start(xlsx(guests(2, vip={1}), ev(cap=3)))
        e.receive("g2@example.com", "yes", 1)
        e.advance(45)
        r = e.receive("host@example.com", "Please seat her\nG001 | ATTENDING | 2", 50)
        self.assertTrue(r["ok"])
        rev = [m for m in e.outbox if m["subject"] == "[EV-01] Final headcount (revised)"]
        self.assertEqual(len(rev), 1)
        self.assertIn("G001 | ATTENDING | 2", rev[0]["body"])
        self.assertIn("Total headcount: 3", rev[0]["body"])

    def test_host_override_over_capacity_rejected(self):
        e, _ = app.start(xlsx(guests(2, vip={1}), ev(cap=2)))
        e.receive("g2@example.com", "yes", 1)
        e.advance(45)
        r = e.receive("host@example.com", "G001 | ATTENDING | 2", 50)
        self.assertFalse(r["ok"])
        self.assertEqual(len([m for m in e.outbox if "Final headcount" in m["subject"]]), 1)

    def test_host_frees_seat_waitlisted_promoted(self):
        e, _ = app.start(xlsx(guests(2), ev(cap=1)))
        e.receive("g1@example.com", "yes", 1)
        e.receive("g2@example.com", "yes", 2)
        e.advance(45)
        self.assertTrue(e.receive("host@example.com", "G001 | DECLINED | 0", 50)["ok"])
        self.assertEqual([m["to"] for m in e.outbox if m["kind"] == "seat_opened"], ["g2@example.com"])
        self.assertIn("G002 | ATTENDING | 1", e.outbox[-2]["body"])

    def test_host_garbage_gets_help(self):
        e, _ = app.start(xlsx(guests(1)))
        r = e.receive("host@example.com", "what's happening?", 5)
        self.assertFalse(r["ok"])
        self.assertTrue(e.outbox[-1]["subject"].startswith("[EV-01]"))


class BadInput(unittest.TestCase):
    def assertRejected(self, data, needle, host_told=True):
        out = app.simulate(data, [{"at": 1, "from": "g1@example.com", "text": "yes"}])
        self.assertFalse(out["ok"])
        self.assertTrue(any(needle.lower() in e.lower() for e in out["errors"]), out["errors"])
        self.assertFalse(any(m["to"] != "host@example.com" for m in out["outbox"]), "a guest was emailed")
        self.assertEqual(len(out["outbox"]), 1 if host_told else 0)
        for m in out["outbox"]:
            self.assertTrue(m["subject"].startswith("["))
            self.assertIn(needle.lower(), m["body"].lower())

    def test_missing_guest_sheet(self):
        self.assertRejected(xlsx(drop=("guests",)), "Missing sheet 'Guests'")

    def test_missing_event_sheet(self):
        self.assertRejected(xlsx(drop=("event",)), "Missing sheet 'Event'", host_told=False)

    def test_empty_guest_list(self):
        self.assertRejected(xlsx([]), "guest list is empty")

    def test_guest_no_email(self):
        self.assertRejected(xlsx([["G001", "A", "", "No"], ["G002", "B", "b@x.com", "No"]]), "missing email")

    def test_guest_bad_email(self):
        self.assertRejected(xlsx([["G001", "A", "not-an-email", "No"]]), "not a valid email")

    def test_no_host_email(self):
        self.assertRejected(xlsx(event=["EV-01", "D", 60, "", 15, 45]), "missing host_email", host_told=False)

    def test_bad_host_email(self):
        self.assertRejected(xlsx(event=["EV-01", "D", 60, "host at example", 15, 45]), "host_email", host_told=False)

    def test_no_event_row(self):
        self.assertRejected(xlsx(event=False), "no event row", host_told=False)

    def test_missing_event_id(self):
        self.assertRejected(xlsx(event=["", "D", 60, "host@example.com", 15, 45]), "event_id")

    def test_duplicate_ids_and_emails(self):
        self.assertRejected(xlsx([["G001", "A", "a@x.com", "No"], ["G001", "B", "b@x.com", "No"]]), "duplicate guest_id")
        self.assertRejected(xlsx([["G001", "A", "a@x.com", "No"], ["G002", "B", "A@x.com", "No"]]), "also used by")

    def test_bad_numbers(self):
        for cap in (0, -5, "sixty", None, 10.5):
            self.assertRejected(xlsx(event=["EV-01", "D", cap, "host@example.com", 15, 45]), "venue_capacity")
        self.assertRejected(xlsx(event=["EV-01", "D", 60, "host@example.com", 0, 45]), "reminder_gap_minutes")
        self.assertRejected(xlsx(event=["EV-01", "D", 60, "host@example.com", 15, "soon"]), "rsvp_window_minutes")

    def test_bad_vip(self):
        self.assertRejected(xlsx([["G001", "A", "a@x.com", "perhaps"]]), "vip must be")

    def test_missing_column(self):
        self.assertRejected(xlsx(ghdr=["guest_id", "name", "vip"]), "missing column")

    def test_not_excel(self):
        for data in (b"", b"hello,world\n1,2", b"PK\x03\x04garbage", (ROOT / "app.py").read_bytes()):
            out = app.simulate(data)
            self.assertFalse(out["ok"])
            self.assertEqual(out["outbox"], [])

    def test_bad_replies_do_not_crash(self):
        out = app.simulate(xlsx(), [{"at": "soon", "from": "x"}])
        self.assertTrue(out["ok"])
        out = app.simulate(xlsx(), [{"at": 1, "from": None, "text": None}, {"at": -5, "from": "neha.joshi@example.com", "text": "yes"}])
        self.assertEqual(final(out)[0]["G001"], ("ATTENDING", 1))


class Tolerant(unittest.TestCase):
    def test_messy_but_valid(self):
        data = xlsx([["G001", "  Neha ", " NEHA@Example.com ", "yes"], [None, None, None, None], ["G002", None, "b@x.com", "N"], [2, "Num ID", "c@x.com", True]],
                    ["EV-07", "Dinner", "60", "Host@Example.com", "15", "45"], gname=" guests ", ename="EVENT",
                    ghdr=["Guest ID", "Name", "Email", "VIP", "notes"], ehdr=[h.upper() for h in HDR_E])
        out = app.simulate(data, [{"at": 1, "from": "neha@example.com", "text": "yes"}])
        self.assertTrue(out["ok"], out["errors"])
        lines, _ = final(out)
        self.assertEqual(set(lines), {"G001", "G002", "2"})
        self.assertTrue(all(m["subject"].startswith("[EV-07]") for m in out["outbox"]))


class Invariants(unittest.TestCase):
    """Random rosters and replies; properties that must hold for every run."""
    TEXTS = ["yes", "no", "maybe", "yes +1", "yes with my wife and two kids, vegetarian", "stop emailing me",
             "not sure", "", "who else?", "can't make it", "Yes, family of 3, jain", "yes bringing 9 friends", "ok"]

    def test_fuzz(self):
        rnd = random.Random(7)
        for run in range(300):
            n = rnd.randint(1, 30)
            gap, win = rnd.choice([1, 5, 15, 30, 60]), rnd.choice([10, 45, 90, 120])
            data = xlsx(guests(n, vip=set(rnd.sample(range(1, n + 1), rnd.randint(0, n)))), ev(cap=rnd.randint(1, 40), gap=gap, win=win, eid=f"EV-{run}"))
            replies = [{"at": rnd.uniform(0, win + 10), "from": f"g{rnd.randint(1, n + 2)}@example.com", "text": rnd.choice(self.TEXTS)}
                       for _ in range(rnd.randint(0, 3 * n))]
            out = app.simulate(data, replies)
            tag = f"[EV-{run}]"
            lines, body = final(out)
            total = int(body.split("Total headcount: ")[1].split()[0])
            self.assertEqual(total, sum(c for _, c in lines.values()))
            self.assertLessEqual(total, int(body.split("Venue capacity: ")[1].split()[0]))
            self.assertEqual(len(lines), n)
            recipients = {f"g{i}@example.com" for i in range(1, n + 1)} | {"host@example.com"}
            for m in out["outbox"]:
                self.assertTrue(m["subject"].startswith(tag), m["subject"])
                self.assertIn(m["to"], recipients)  # nobody else, ever (no caterer)
            for g in out["guests"]:
                sent = [m for m in out["outbox"] if m["to"] == g["email"]]
                self.assertLessEqual(sum(m["kind"] == "reminder" for m in sent), 2)
                self.assertLessEqual(sum(m["kind"] == "clarify" for m in sent), 1)
                self.assertEqual(sum(m["kind"] == "invite" for m in sent), 1)
                if g["status"] == "NO_REPLY" and g["vip"]:
                    self.assertIn(f"{tag} ESCALATION [{g['guest_id']}]", [m["subject"] for m in out["outbox"]])
                # after a decline or opt-out, silence
                stop_at = next((l["at"] for l in out["log"] if l.get("guest_id") == g["guest_id"] and l.get("parsed", {}).get("intent") == "no"
                                or (l.get("guest_id") == g["guest_id"] and l.get("parsed", {}).get("optout"))), None)
                if stop_at is not None:
                    self.assertEqual([m for m in sent if m["at"] > stop_at], [])


class RealEmail(unittest.TestCase):
    """A run never emails anyone; /api/send only sends with an explicit confirm, capped, valid addresses only."""

    def test_send_requires_confirm_and_list(self):
        import web
        for body in (b'{"emails":[{"to":"a@b.com"}]}', b'{"confirm":true}', b'{"confirm":"yes","emails":[{"to":"a@b.com"}]}'):
            self.assertIn(web.dispatch("send", "POST", "/api/send", body)[0], (400, 503))

    def test_bad_address_is_refused_without_network(self):
        import mailer
        r = mailer.send([{"to": "not-an-email", "subject": "x", "body": "y"}])
        self.assertEqual((r[0]["ok"], r[0]["error"]), (False, "not a valid email address"))


class SplitFiles(unittest.TestCase):
    """Sheets may arrive as separate files; a single "xlsx_base64" upload behaves exactly as before."""

    def _call(self, body):
        import json
        import web
        code, out = web.dispatch("simulate", "POST", "/api/simulate", json.dumps(body).encode())[:2]
        self.assertEqual(code, 200)
        return out

    def _b64(self, name):
        import base64
        return base64.b64encode((ROOT / "samples" / name).read_bytes()).decode()

    def test_files_list_runs_end_to_end(self):
        out = self._call({"files": [{"name": "e.xlsx", "xlsx_base64": self._b64("30a_event_only.xlsx")},
                                    {"name": "g.xlsx", "xlsx_base64": self._b64("30b_guests_only.xlsx")}], "use_llm": False})
        self.assertTrue(out["ok"], out.get("errors"))
        self.assertEqual(out["event_id"], "EV-30")
        self.assertEqual(len(out["guests"]), 4)

    def test_single_upload_wins_when_both_sent(self):
        out = self._call({"xlsx_base64": self._b64("01_template_exact.xlsx"), "files": "ignored", "use_llm": False})
        self.assertEqual(out["event_id"], "EV-01")

    def test_junk_entries_are_errors_not_crashes(self):
        out = self._call({"files": ["not-an-object", {"name": "x.xlsx", "xlsx_base64": "%%%"}], "use_llm": False})
        self.assertFalse(out["ok"])
        self.assertTrue(any("x.xlsx" in e for e in out["errors"]), out["errors"])



class GmailOAuth(unittest.TestCase):
    """Connect-Gmail plumbing, all offline: state signing, cookie parsing, routing, and that a forged sid can't send."""

    def setUp(self):
        import os
        self._env = {k: os.environ.get(k) for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET")}
        os.environ.update(GOOGLE_CLIENT_ID="cid.apps.googleusercontent.com", GOOGLE_CLIENT_SECRET="test-secret")

    def tearDown(self):
        import os
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_state_is_signed_and_expires(self):
        import gmail
        st = gmail.make_state(now=1000)
        self.assertTrue(gmail.check_state(st, now=1100))
        self.assertFalse(gmail.check_state(st, now=1000 + gmail.STATE_TTL + 1))
        self.assertFalse(gmail.check_state("1000.deadbeef", now=1100))
        self.assertFalse(gmail.check_state("", now=1100))

    def test_only_registered_origins_are_used(self):
        import gmail
        self.assertEqual(gmail.redirect_uri("localhost:3017"), "http://localhost:3017/api/oauth_callback")
        self.assertEqual(gmail.redirect_uri("evil.example.com"), gmail.PROD_ORIGIN + "/api/oauth_callback")
        self.assertIn("gmail.send", gmail.auth_url("x"))
        self.assertIn("Secure", gmail.set_cookie("s", "x.vercel.app"))
        self.assertIn("Max-Age=0", gmail.set_cookie("", "x.vercel.app"))

    def test_cookie_parsing(self):
        import gmail
        self.assertEqual(gmail.cookie_sid("a=1; bb_gmail=XYZ; b=2"), "XYZ")
        self.assertIsNone(gmail.cookie_sid("a=1"))
        self.assertIsNone(gmail.cookie_sid(""))

    def test_query_string_cannot_forge_session(self):
        import web
        seen = {}
        orig = web.ROUTES["gmail"]
        web.ROUTES["gmail"] = lambda body, q: (seen.update(q) or (200, {}))
        try:
            web.dispatch("gmail", "GET", "/api/gmail?_sid=forged&_host=evil", b"", host="h", cookie="")
        finally:
            web.ROUTES["gmail"] = orig
        self.assertEqual((seen["_sid"], seen["_host"]), ([None], ["h"]))

    def test_callback_rejects_bad_state_and_cancel(self):
        import web
        for qs, why in (("?code=abc&state=1.bad", "expired"), ("?error=access_denied", "access_denied"), ("", "cancelled")):
            code, _, _, hdr = web.dispatch("oauth_callback", "GET", "/api/oauth_callback" + qs, b"", host="h")
            self.assertEqual(code, 302)
            self.assertIn(f"gmail={why}", hdr["Location"])
            self.assertNotIn("Set-Cookie", hdr)

    def test_send_uses_given_transport(self):
        import mailer
        calls = []
        r = mailer.send([{"to": "a@b.com", "subject": "s", "body": "b"}], lambda *a: calls.append(a) or {"ok": True, "via": "gmail"})
        self.assertEqual((calls, r[0]["via"]), ([("a@b.com", "s", "b")], "gmail"))


    def test_visitors_only_reach_sheet_guests_within_daily_cap(self):
        import base64
        import store
        import web
        body = {"xlsx_base64": base64.b64encode((ROOT / "sample.xlsx").read_bytes()).decode()}
        guest = {"to": "Neha.Joshi@example.com ", "subject": "s", "body": "b"}
        stranger = {"to": "someone@else.com", "subject": "s", "body": "b"}
        orig = store.sent_today
        try:
            store.sent_today = lambda via: 0
            ok, refused = web._shared_allowance(body, [guest, stranger])
            self.assertEqual((len(ok), [r["error"] for r in refused]), (1, ["not a guest or the host in the uploaded sheet"]))
            store.sent_today = lambda via: web.SHARED_DAILY
            ok, refused = web._shared_allowance(body, [guest])
            self.assertEqual((ok, refused[0]["error"]), ([], "daily limit reached"))
            store.sent_today = lambda via: None  # database down: fail closed
            self.assertEqual(web._shared_allowance(body, [guest])[0], [])
            self.assertEqual(web._shared_allowance({}, [guest])[0], [])  # no sheet, no recipients
        finally:
            store.sent_today = orig



    def test_expired_gmail_is_explained_and_forgotten(self):
        import web, store, gmail, mailer
        saved = (store.get_gmail, store.delete_gmail, store.log_emails, store.sent_today, gmail.sender)
        gone = []
        try:
            store.get_gmail = lambda h: ("host@gmail.com", "rt") if h == store.OWNER else None
            store.delete_gmail = gone.append
            store.log_emails = lambda rows: None
            store.sent_today = lambda via: 0
            gmail.sender = lambda rt, frm: (lambda to, s, b: {"ok": False, "error": "Gmail: Google 400: Token has been expired or revoked."})
            body = {"confirm": True, "xlsx_base64": __import__("base64").b64encode((ROOT / "sample.xlsx").read_bytes()).decode(),
                    "emails": [{"to": "neha.joshi@example.com", "subject": "s", "body": "b"}]}
            out = web.dispatch("send", "POST", "/api/send", __import__("json").dumps(body).encode(), host="h")[1]
            self.assertIn("Connect Gmail again", out["results"][0]["error"])
            self.assertEqual(gone, [store.OWNER])
        finally:
            store.get_gmail, store.delete_gmail, store.log_emails, store.sent_today, gmail.sender = saved



class HostDelivery(unittest.TestCase):
    """A run really emails the host (never guests) from the owner's Gmail, unless the address is a placeholder."""

    def _xlsx(self, host, guests=True):
        import io, openpyxl, base64
        wb = openpyxl.load_workbook(ROOT / "sample.xlsx")
        wb["Event"]["D2"] = host
        if not guests:
            wb["Guests"].delete_rows(2, 10)
        buf = io.BytesIO(); wb.save(buf)
        return base64.b64encode(buf.getvalue()).decode()

    def _run(self, body):
        import json, web
        return web.dispatch("simulate", "POST", "/api/simulate", json.dumps(body).encode(), host="h")[1]

    def setUp(self):
        import web, store, gmail, llm
        llm.set_enabled(False)
        self.sent = []
        self.saved = (store.get_gmail, store.sent_today, store.log_emails, gmail.sender, gmail.configured)
        store.get_gmail = lambda h: ("owner@gmail.com", "rt") if h == store.OWNER else None
        store.sent_today = lambda via: 0
        store.log_emails = lambda rows: None
        gmail.configured = lambda: True
        gmail.sender = lambda rt, frm: (lambda to, s, b: self.sent.append((to, s)) or {"ok": True})
        web._DELIVERED.clear()

    def tearDown(self):
        import store, gmail
        store.get_gmail, store.sent_today, store.log_emails, gmail.sender, gmail.configured = self.saved

    def test_real_host_gets_final_and_escalation_only(self):
        out = self._run({"xlsx_base64": self._xlsx("boss@realco.in")})
        d = out["host_delivery"]
        self.assertEqual(d["sent"], 2, d)
        self.assertEqual({to for to, _ in self.sent}, {"boss@realco.in"})
        self.assertTrue(any(s.endswith("Final headcount") for _, s in self.sent))
        self.assertTrue(all(s.startswith("[EV-01]") for _, s in self.sent))
        again = self._run({"xlsx_base64": self._xlsx("boss@realco.in")})["host_delivery"]
        self.assertEqual((again["sent"], len(self.sent)), (0, 2))  # same run twice: no duplicate email

    def test_placeholder_host_is_not_emailed(self):
        d = self._run({"xlsx_base64": self._xlsx("host@example.com")})["host_delivery"]
        self.assertEqual((d["sent"], self.sent), (0, []))
        self.assertIn("placeholder", d["why"])

    def test_bad_file_tells_real_host_and_no_guest(self):
        out = self._run({"xlsx_base64": self._xlsx("boss@realco.in", guests=False)})
        self.assertFalse(out["ok"])
        self.assertEqual([to for to, _ in self.sent], ["boss@realco.in"])

    def test_deliver_false_sends_nothing(self):
        out = self._run({"xlsx_base64": self._xlsx("boss@realco.in"), "deliver": False})
        self.assertNotIn("host_delivery", out); self.assertEqual(self.sent, [])



class LiveRun(unittest.TestCase):
    """Real-clock run against a fake Gmail inbox and a fake Neon: invites, a reply read from email, the final report."""

    def setUp(self):
        import json, types, live, store, gmail, llm
        llm.set_enabled(False)
        self.clock, self.rows, self.seen, self.sent, self.inbox = [1_000_000.0], {}, set(), [], []
        cp = lambda r: json.loads(json.dumps(r))
        fake_store = dict(
            live_create=lambda i, st, e, inp, state: self.rows.__setitem__(i, {"id": i, "started": st, "event_id": e, "input": inp, "state": state, "done": False}) or True,
            live_get=lambda i: cp(self.rows[i]) if i in self.rows else None,
            live_open=lambda: [cp(r) for r in self.rows.values() if not r["done"]],
            live_save=lambda i, state, done: self.rows[i].update(state=cp(state), done=done) or True,
            live_unseen=lambda ids: [i for i in ids if i not in self.seen],
            live_mark_seen=lambda ids: self.seen.update(ids) or True,
            lease_take=lambda s: True, lease_release=lambda: True, lease_free=lambda: False,
            get_gmail=lambda h: ("owner@gmail.com", "rt") if h == store.OWNER else None,
            sent_today=lambda via: 0, log_emails=lambda rows: None, delete_gmail=lambda h: True)
        self.saved = {k: getattr(store, k) for k in fake_store}
        for k, v in fake_store.items():
            setattr(store, k, v)
        self.gsaved = (gmail.configured, gmail.sender, gmail.access_token, gmail.recent_ids, gmail.read_message, live.kick, live.time)
        gmail.configured = lambda: True
        gmail.access_token = lambda rt: "tok"

        def sender(rt, frm):
            def one(to, subject, body):
                self.sent.append((to, subject, body))
                return {"ok": True, "id": f"s{len(self.sent)}", "thread": f"t-{to}"}
            return one
        gmail.sender = sender
        gmail.recent_ids = lambda tok, q, limit=50: [(m["id"], m["thread"]) for m in reversed(self.inbox)]
        gmail.read_message = lambda tok, i, full=False: {**next(m for m in self.inbox if m["id"] == i),
                                                         "text": gmail.reply_text(next(m for m in self.inbox if m["id"] == i)["raw"])}
        live.kick = lambda host="": None
        live.time = types.SimpleNamespace(time=lambda: self.clock[0], sleep=lambda s: None)

    def tearDown(self):
        import store, gmail, live
        for k, v in self.saved.items():
            setattr(store, k, v)
        gmail.configured, gmail.sender, gmail.access_token, gmail.recent_ids, gmail.read_message, live.kick, live.time = self.gsaved

    def _sheet(self, guest="neha@realco.in", host="boss@realco.in"):
        import base64
        wb = openpyxl.load_workbook(ROOT / "sample.xlsx")
        wb["Guests"]["C2"], wb["Event"]["D2"] = guest, host
        buf = io.BytesIO(); wb.save(buf)
        return {"xlsx_base64": base64.b64encode(buf.getvalue()).decode()}

    def test_invite_reply_by_email_then_final(self):
        import live
        code, out = live.start(self._sheet())
        self.assertEqual(code, 201, out)
        self.assertEqual([(t, s) for t, s, _ in self.sent], [("neha@realco.in", "[EV-01] You're invited: Annual Client Dinner - please RSVP")])
        self.clock[0] += 5 * 60  # minute 5: Neha replies by email, quoting the invitation underneath
        self.inbox.append({"id": "m1", "thread": "t-neha@realco.in", "from": "neha@realco.in", "subject": "Re: [EV-01] You're invited",
                           "time": self.clock[0], "raw": "Yes, coming with my wife. She's vegetarian.\n\nOn Mon, 14 Dec, Owner <owner@gmail.com> wrote:\n> 1. Will you be attending? (yes / no)\n> vegan, Jain"})
        live.tick()
        st = live.status(out["id"])
        self.assertEqual(st["replies"][0]["text"], "Yes, coming with my wife. She's vegetarian.")
        self.assertEqual((st["guests"][0]["state"], st["guests"][0]["plus_ones"]), ("yes", 1))
        self.clock[0] += 41 * 60  # minute 46: window (45) has closed
        live.tick(); live.tick()  # the second tick must not resend anything
        final = [b for t, s, b in self.sent if s == "[EV-01] Final headcount"]
        self.assertEqual(len(final), 1)
        self.assertIn("G001 | ATTENDING | 2", final[0]); self.assertIn("vegetarian: 1", final[0])
        self.assertEqual(len(self.sent), 2)  # invite + final: she replied before the reminder, VIP answered so no escalation

    def test_silent_vip_gets_reminders_and_escalation(self):
        import live
        live.start(self._sheet())
        for minute in (16, 31, 46):
            self.clock[0] = 1_000_000.0 + minute * 60
            live.tick()
        subjects = [s for _, s, _ in self.sent]
        self.assertEqual(sum("Reminder" in s for s in subjects), 2)
        self.assertIn("[EV-01] ESCALATION [G001]", subjects)
        self.assertIn("G001 | NO_REPLY | 0", [b for _, s, b in self.sent if s.endswith("Final headcount")][0])

    def test_placeholder_only_sheet_is_refused_and_bad_sheet_tells_host(self):
        import live
        code, out = live.start(self._sheet(guest="neha@example.com"))
        self.assertEqual((code, self.sent), (422, []))
        self.assertIn("placeholder", out["errors"][0])
        code, out = live.start(self._sheet(guest=None))
        self.assertEqual(code, 422)
        self.assertEqual([t for t, _, _ in self.sent], ["boss@realco.in"])

    def test_reply_text_drops_quotes_and_signatures(self):
        import gmail
        self.assertEqual(gmail.reply_text("No, sorry\r\n\r\nOn Tue, Dec 15, 2026 at 9:00 AM Basil\r\n<x@y.com> wrote:\r\n> yes / no"), "No, sorry")
        self.assertEqual(gmail.reply_text("Maybe\n--\nRavi\nCEO"), "Maybe")
        self.assertEqual(gmail.reply_text("yes 2 of us\n-----Original Message-----\nFrom: a"), "yes 2 of us")


class GeminiFailures(unittest.TestCase):
    def test_a_failed_read_is_retried_later_not_cached(self):
        calls = []
        orig, prev = llm._call, llm.set_enabled(True)
        try:
            llm._call = lambda t: calls.append(t) or (None if len(calls) == 1 else {"intent": "yes"})
            os_key = llm.os.environ.setdefault("GEMINI_API_KEY", "test")
            self.assertIsNone(llm.classify("zz-retry-test"))
            self.assertIsNone(llm.classify("zz-retry-test"))  # inside the retry window: not called again
            llm.FAILED["zz-retry-test"] -= llm.RETRY_S + 1
            self.assertEqual(llm.classify("zz-retry-test"), {"intent": "yes"})
            self.assertEqual(len(calls), 2)
        finally:
            llm._call = orig
            llm.set_enabled(prev)
            llm.CACHE.pop("zz-retry-test", None)


if __name__ == "__main__":
    unittest.main()
