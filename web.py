"""Stateless web API shared by Vercel functions (api/*.py) and the local dev server.

  .venv/bin/python web.py --port 3000     # serves public/ and /api/* locally
Every endpoint takes JSON and returns JSON, so an automated test script can drive it directly.
"""
import base64
import hashlib
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import app  # noqa: E402
import gmail  # noqa: E402
import live  # noqa: E402
import llm  # noqa: E402
import mailer  # noqa: E402
import parse  # noqa: E402
import roster  # noqa: E402
import store  # noqa: E402
from evals import run_evals, system  # noqa: E402

MAX_BODY = 8 * 1024 * 1024
MAX_TEXT = 4000


def _b64(v):
    try:
        return base64.b64decode(v or "", validate=False)
    except (ValueError, TypeError):
        return b"\x00"  # not base64: let the roster loader report "could not read the file"


def _xlsx(body):
    """One workbook in "xlsx_base64" (unchanged), or sheets split across "files": [{"name", "xlsx_base64"}]."""
    files = body.get("files")
    if "xlsx_base64" in body or not isinstance(files, list):
        return _b64(body.get("xlsx_base64"))
    return [(str(f.get("name") or ""), _b64(f.get("xlsx_base64"))) if isinstance(f, dict) else ("", b"\x00") for f in files]


def _reader(use):
    """use_llm from the request: true/false, or absent = Gemini when configured."""
    llm.set_enabled(bool(use) if use is not None else True)


# ---------------- routes: (body, query) -> (status, obj) or (status, bytes, filename) ----------------
def r_health(body, q):
    return 200, {"ok": True, "gemini": llm.configured(), "model": os.environ.get("LLM_MODEL", "gemini-3.8-flash"),
                 "email": mailer.configured() or gmail.configured(), "resend": mailer.configured(),
                 "gmail": gmail.configured() and store.configured(), "database": store.configured()}


def r_simulate(body, q):
    _reader(body.get("use_llm"))
    t = time.time()
    out = app.simulate(_xlsx(body), body.get("replies") or [], body.get("host_messages") or [])
    out["ms"] = round((time.time() - t) * 1000)
    out["llm_status"] = dict(llm.STATUS)
    if out.get("feedback"):  # host corrections go to the shared inbox (Neon) when it is configured
        out["feedback_saved"] = store.save_corrections(out["feedback"])
    if body.get("deliver") is not False:
        out["host_delivery"] = _deliver_to_host(body, out)
    return 200, out


HOST_KINDS = {"final", "escalation", "roster_error", "host_help"}
PLACEHOLDER = re.compile(r"@(?:[^@]*\.)?(?:example\.(?:com|org|net)|test|invalid|localhost|example)$", re.I)
_DELIVERED = {}  # run fingerprint -> time, so re-running the same file and replies doesn't email the host twice


def _deliver_to_host(body, out):
    """The brief's promise made real: the host's own emails (Final headcount, ESCALATION, or what's wrong with
    the file) really go out from the owner's Gmail. Guests are never emailed by a run."""
    msgs = [m for m in out.get("outbox") or [] if m.get("kind") in HOST_KINDS]
    host = msgs[0]["to"] if msgs else None
    res = {"to": host, "sent": 0, "subjects": [m["subject"] for m in msgs]}
    if not host:
        return {**res, "why": "The file has no usable host email, so there is no one to email."}
    if PLACEHOLDER.search(host):
        return {**res, "why": f"{host} is a placeholder address, so nothing was emailed. Put a real host email in the Event sheet to receive the report."}
    acct = store.get_gmail(store.OWNER) if gmail.configured() else None
    if not acct:
        return {**res, "why": "Real email is off right now (the sender Gmail isn't connected). Everything the host would receive is shown on this page."}
    key = hashlib.sha256(json.dumps([body.get("xlsx_base64"), body.get("files"), body.get("replies"),
                                     body.get("host_messages")], sort_keys=True, default=str).encode()).hexdigest()
    now = time.time()
    if now - _DELIVERED.get(key, 0) < 600:
        return {**res, "why": f"Already emailed to {host} for this exact run in the last 10 minutes."}
    used = store.sent_today("gmail-shared")
    if used is None or used + len(msgs) > SHARED_DAILY:
        return {**res, "why": "Today's email allowance is used up, so nothing was emailed. The report is shown here."}
    results = mailer.send(msgs, gmail.sender(acct[1], acct[0]))
    for r in results:
        r["via"] = "gmail-shared"
    _forget_dead_token(results, store.OWNER)
    store.log_emails(results)
    sent = sum(r["ok"] for r in results)
    if sent:
        _DELIVERED[key] = now
    return {**res, "sent": sent, "from": acct[0],
            "why": None if sent == len(msgs) else "; ".join(sorted({str(r.get("error")) for r in results if not r["ok"]}))}


def _forget_dead_token(results, sid_hash):
    """Google refused the token: say so plainly and drop it, so the page shows 'not connected' instead of failing again."""
    dead = False
    for r in results:
        err = str(r.get("error") or "")
        if "invalid_grant" in err or "expired or revoked" in err:
            dead, r["error"] = True, "The sender Gmail connection has expired, so nothing was sent. The site owner needs to click Connect Gmail again."
    if dead:
        store.delete_gmail(sid_hash)


SHARED_DAILY = 300  # sends from the owner's Gmail by visitors, all visitors together, rolling 24h
# shortcut: count-then-send, so simultaneous requests can overshoot by up to 10; lock in SQL if abused


def r_send(body, q):
    """Really send emails the user picked from a run's outbox. Explicit only: a run never emails anyone.

    Transport: this browser's own Gmail > the owner's Gmail (visitors: sheet addresses only, capped) > Resend.
    """
    emails = body.get("emails")
    if body.get("confirm") is not True or not isinstance(emails, list) or not emails:
        return 400, {"ok": False, "error": 'send needs {"confirm": true, "emails": [{"to", "subject", "body"}]}'}
    if not all(isinstance(m, dict) for m in emails):
        return 400, {"ok": False, "error": "each email must be an object"}
    acct, via = _gmail_account(q), "gmail"
    if not acct and gmail.configured():
        acct, via = store.get_gmail(store.OWNER), "gmail-shared"
    if not acct and not mailer.configured():
        return 503, {"ok": False, "error": "email is not configured: connect Gmail, or set RESEND_API_KEY"}
    emails = emails[:mailer.MAX_PER_REQUEST]
    refused = []
    if via == "gmail-shared" and acct:
        emails, refused = _shared_allowance(body, emails)
    results = mailer.send(emails, gmail.sender(acct[1], acct[0]) if acct else None) if emails else []
    for r in results:
        r["via"] = via if acct else "resend"
        err = str(r.get("error") or "")
        if not acct and ("testing email" in err or "own email address" in err):
            r["error"] = "Real sending is off: the sender Gmail isn't connected right now, so nothing was sent. The run, the report and every email are still shown here."
    if acct:
        _forget_dead_token(results, store.OWNER if via == "gmail-shared" else gmail.sid_hash(q["_sid"][0]))
    store.log_emails(results)
    results += refused
    note = (f"Only the first {mailer.MAX_PER_REQUEST} emails are sent per request." if len(body["emails"]) > mailer.MAX_PER_REQUEST else None)
    return 200, {"ok": bool(results) and all(r["ok"] for r in results), "sent": sum(r["ok"] for r in results),
                 "results": results, "note": note, "via": via if acct else "resend", "from": acct[0] if acct else None}


def _shared_allowance(body, emails):
    """Visitors sending from the owner's Gmail: only to the guests and host in the sheet sent with the request,
    within the daily cap."""
    try:
        event, guests, errors, _ = roster.load(_xlsx(body))
    except Exception:  # noqa: BLE001  a bad sheet just means no allowed recipients
        event, guests, errors = None, [], ["unreadable"]
    allowed = set() if errors else {g["email"] for g in guests}
    if event and event.get("host_email"):  # the host is told about a bad file too
        allowed.add(str(event["host_email"]).strip().lower())
    used = store.sent_today("gmail-shared")
    left = 0 if used is None else max(0, SHARED_DAILY - used)
    ok, refused = [], []
    for m in emails:
        to = str(m.get("to") or "").strip().lower()
        why = ("not a guest or the host in the uploaded sheet" if to not in allowed
               else "daily limit reached" if len(ok) >= left else None)
        if why:
            refused.append({"to": to, "subject": str(m.get("subject") or "")[:300], "ok": False, "error": why})
        else:
            ok.append(m)
    return ok, refused


# ---------------- Gmail OAuth: connect once, then "Send for real" goes out from the host's own Gmail ----------------
def _gmail_account(q):
    sid = q["_sid"][0]
    return store.get_gmail(gmail.sid_hash(sid)) if sid and gmail.configured() else None


def _redirect(to, cookie=None):
    return 302, b"", None, {"Location": to, **({"Set-Cookie": cookie} if cookie else {})}


def r_oauth_start(body, q):
    if not (gmail.configured() and store.configured()):
        return 503, {"ok": False, "error": "Gmail sign-in is not configured (GOOGLE_CLIENT_ID/SECRET and DATABASE_URL)"}
    return _redirect(gmail.auth_url(q["_host"][0]))


def r_oauth_callback(body, q):
    host = q["_host"][0]
    one = lambda k: (q.get(k) or [""])[0]  # noqa: E731
    if one("error") or not one("code"):
        return _redirect("/?gmail=" + quote(one("error") or "cancelled") + "#mail")
    if not gmail.configured() or not gmail.check_state(one("state")):
        return _redirect("/?gmail=expired#mail")
    try:
        email, refresh = gmail.exchange(one("code"), host)
    except RuntimeError as e:
        return _redirect("/?gmail=" + quote(str(e)[:120]) + "#mail")
    sid, h = gmail.new_session()
    owner = store.get_gmail(store.OWNER)
    if not owner or owner[0] == email:  # first to connect becomes the sender for everyone; the same person can renew
        store.save_gmail(store.OWNER, email, refresh)
    if not store.save_gmail(h, email, refresh):
        return _redirect("/?gmail=" + quote("could not save the connection: " + str(store.LAST_ERROR["error"])[:80]) + "#mail")
    return _redirect("/?gmail=connected#mail", gmail.set_cookie(sid, host))


def r_live(body, q):
    """Live RSVPs with real email.
    POST {"xlsx_base64"} or {"files"}: start (invites go out now). GET ?id=: status. ?op=loop: run the clock."""
    host, op = q["_host"][0], (q.get("op") or [""])[0]
    if op == "loop":
        return 200, live.loop(host)
    if "xlsx_base64" in body or "files" in body:
        return live.start(body, host)
    id_ = (q.get("id") or [""])[0]
    if not id_:
        return 400, {"ok": False, "error": 'POST the sheet as {"xlsx_base64": ...} to start, or GET /api/live?id=<id> for status'}
    out = live.status(id_, host)
    return (200 if out.get("ok") else 404), out


def r_gmail(body, q):
    """GET: who is connected in this browser. POST {"disconnect": true}: forget it."""
    op = (q.get("op") or [""])[0]  # Hobby plan caps functions at 12, so vercel.json rewrites oauth_* here
    if op in ("start", "callback"):
        return ROUTES["oauth_" + op](body, q)
    if body.get("disconnect") is True:
        sid = q["_sid"][0]
        acct, owner = _gmail_account(q), store.get_gmail(store.OWNER)
        if acct and owner and acct[0] == owner[0]:  # the owner disconnecting stops sending for everyone
            store.delete_gmail(store.OWNER)
        if sid:
            store.delete_gmail(gmail.sid_hash(sid))
        return 200, {"ok": True, "connected": False}, None, {"Set-Cookie": gmail.set_cookie("", q["_host"][0])}
    acct = _gmail_account(q)
    owner = store.get_gmail(store.OWNER) if gmail.configured() else None
    used = store.sent_today("gmail-shared") if owner else None
    return 200, {"ok": True, "configured": gmail.configured() and store.configured(),
                 "connected": bool(acct), "email": acct[0] if acct else None,
                 "shared_from": owner[0] if owner else None,
                 "shared_left": None if used is None else max(0, SHARED_DAILY - used)}


def r_feedback(body, q):
    if not store.configured():
        return 200, {"ok": True, "shared": False, "items": []}
    items = store.list_corrections()
    if items is None:
        return 503, {"ok": False, "shared": True, "error": "feedback store unavailable", "detail": store.LAST_ERROR["error"]}
    return 200, {"ok": True, "shared": True, "items": items}


def r_validate(body, q):
    ev, guests, errors, warnings = roster.load(_xlsx(body))
    return 200, {"ok": not errors, "event": ev, "guests": guests, "errors": errors, "warnings": warnings}


def r_samples(body, q):
    f = (q.get("file") or [None])[0]
    if f:
        path = (system.SAMPLES / f).resolve()
        if path.parent != system.SAMPLES or path.suffix != ".xlsx" or not path.exists():
            return 404, {"ok": False, "error": "no such sample"}
        if (q.get("format") or [""])[0] == "base64":
            return 200, {"file": f, "xlsx_base64": base64.b64encode(path.read_bytes()).decode()}
        return 200, path.read_bytes(), f
    return 200, {"cases": system.cases()}


def r_template(body, q):
    return 200, (ROOT / "sample.xlsx").read_bytes(), "BasilBrass_Input_Template.xlsx"


def r_reader(body, q):
    text = str(body.get("text") or "")[:MAX_TEXT]
    rules = parse.rules(text)
    llm.set_enabled(True)
    model = llm.classify(text) if llm.available() else None
    final = parse.parse(text)
    return 200, {"rules": rules, "gemini": model, "final": final, "gemini_available": llm.available(),
                 "gemini_error": None if model or not llm.available() else llm.STATUS["last_error"]}


def r_evals(body, q):
    which = body.get("set") if body.get("set") in run_evals.SETS else "tuning"
    use = bool(body.get("use_llm"))
    t = time.time()
    r = run_evals.evaluate(run_evals.SETS[which], use_llm=use)
    r.update(set=which, ms=round((time.time() - t) * 1000))
    return 200, r


RUBRIC = [
    {"id": "accept", "title": "Accepts and processes new test cases, start to finish", "items": [
        {"req": "Reads the exact template the brief provides", "ev": ["sample:01a", "sample:01b", "test_app.Sample.test_provided_template_runs"]},
        {"req": "Tolerates near-miss formats: header spelling, sheet names, numbers as text, blank rows, extra columns",
         "ev": ["sample:05", "sample:06", "sample:08", "sample:09", "test_app.Tolerant.test_messy_but_valid"]},
        {"req": "Handles a full-size event (120 guests, capacity 100)", "ev": ["sample:04"]},
        {"req": "Also accepts the sheets as separate files: event file plus one or more guest files",
         "ev": ["sample:30", "sample:31", "sample:32", "test_app.SplitFiles.test_files_list_runs_end_to_end",
                "test_app.SplitFiles.test_single_upload_wins_when_both_sent"]},
        {"req": "Never crashes: 300 randomly generated events with random replies", "ev": ["test_app.Invariants.test_fuzz"]},
        {"req": "Accepts replies in loose shapes (email, Name <email>, guest ID, text/body, bad minutes)",
         "ev": ["test_app.Flow.test_sender_formats", "test_app.BadInput.test_bad_replies_do_not_crash"]},
    ]},
    {"id": "output", "title": "Output as expected for valid cases", "items": [
        {"req": "One email titled Final headcount, one ‘G001 | ATTENDING | 2’ line per guest, total and dietary counts",
         "ev": ["sample:01a", "sample:02", "test_app.Sample.test_provided_template_runs"]},
        {"req": "Seats include plus-ones; dietary counted only for seated guests",
         "ev": ["sample:02", "test_app.Capacity.test_dietary_only_counts_seated", "test_app.Capacity.test_exact_fill"]},
        {"req": "Never over capacity: VIPs first, then reply order, parties never split, waitlist told clearly",
         "ev": ["sample:03", "test_app.Capacity.test_vip_beats_earlier_reply", "test_app.Capacity.test_reply_order_and_party_not_split",
                "test_app.Capacity.test_vips_alone_exceed_capacity"]},
        {"req": "Reminders after the gap, two at most, only to silent guests",
         "ev": ["sample:01b", "sample:07", "test_app.Flow.test_reminders_max_two_then_stop", "test_app.Flow.test_reminder_not_after_close",
                "test_app.Flow.test_replied_guest_gets_no_reminder"]},
        {"req": "Declined guests and opt-outs are never emailed again",
         "ev": ["sample:01e", "test_app.Flow.test_declined_never_emailed_again", "test_app.Flow.test_optout_never_emailed_again",
                "test_app.Flow.test_yes_with_optout_attends_but_gets_no_mail"]},
        {"req": "Unclear reply gets one clarification; still unclear means not attending",
         "ev": ["sample:01c", "sample:01d", "test_app.Flow.test_maybe_then_yes", "test_app.Flow.test_maybe_twice_counts_not_attending_one_clarify_only",
                "test_app.Flow.test_maybe_no_answer_to_clarify"]},
        {"req": "Silent VIP: not counted, separate ESCALATION [Gxxx] email to the host",
         "ev": ["sample:01b", "sample:02", "test_app.Sample.test_provided_template_vip_silent"]},
        {"req": "Every subject starts with [EVENT-ID]; nobody but guests and host is ever emailed (no caterer)",
         "ev": ["test_app.Invariants.test_fuzz", "sample:09", "sample:27"]},
    ]},
    {"id": "errors", "title": "Exceptions as expected: right error, nothing sent to guests, app keeps running", "items": [
        {"req": "Missing Guests or Event sheet", "ev": ["sample:10", "sample:11"]},
        {"req": "Empty guest list", "ev": ["sample:12"]},
        {"req": "Guest with no email, or an invalid one", "ev": ["sample:13", "sample:15"]},
        {"req": "Event with no host email, or an invalid one", "ev": ["sample:14", "sample:28"]},
        {"req": "Duplicate guest IDs or shared emails", "ev": ["sample:16", "sample:17"]},
        {"req": "Capacity or timings that make no sense", "ev": ["sample:18", "sample:19", "sample:20"]},
        {"req": "Bad VIP value, missing column, no event row, no event ID", "ev": ["sample:21", "sample:22", "sample:23", "sample:27"]},
        {"req": "Not an Excel file: CSV renamed, corrupt, zero bytes", "ev": ["sample:24", "sample:25", "sample:26", "test_app.BadInput.test_not_excel"]},
        {"req": "Many problems at once are all listed together", "ev": ["sample:29"]},
        {"req": "Split-file mistakes: two Event sheets, a guest in two files, no Event file, one unreadable file",
         "ev": ["sample:33", "sample:34", "sample:35", "sample:36", "test_app.SplitFiles.test_junk_entries_are_errors_not_crashes"]},
        {"req": "Unknown senders, replies after close, unreadable host messages",
         "ev": ["test_app.Flow.test_unknown_sender_and_late_reply_ignored", "test_app.HostLoop.test_host_garbage_gets_help"]},
    ]},
    {"id": "hitl", "title": "Human in the loop, feedback loop and evals", "items": [
        {"req": "Host can seat an escalated VIP by replying with a line; revised report follows",
         "ev": ["test_app.HostLoop.test_host_seats_escalated_vip"]},
        {"req": "Host corrections can’t break capacity or silently bump a seated guest",
         "ev": ["test_app.HostLoop.test_host_override_over_capacity_rejected"]},
        {"req": "Freed seat promotes the waitlist and tells the guest", "ev": ["test_app.HostLoop.test_host_frees_seat_waitlisted_promoted"]},
        {"req": "Reply reader meets its gates with zero false ‘yes’ (tuning set, offline rules)", "ev": ["eval:tuning"]},
    ]},
]


def r_rubric(body, q):
    t = time.time()
    tests = {r["test"]: r for r in system.run_unit_tests()}
    samples = {f"sample:{r['id']}": r for r in system.run_all(use_llm=False)}
    ev = run_evals.evaluate(run_evals.SETS["tuning"], use_llm=False)
    evidence = {**{k: {"ok": v["ok"], "label": k.split(".")[-1].replace("test_", "").replace("_", " "), "kind": "test"} for k, v in tests.items()},
                **{k: {"ok": v["passed"], "label": f"{v['id']} · {v['title']}", "kind": "sample",
                       "checks": v["checks"]} for k, v in samples.items()},
                "eval:tuning": {"ok": ev["passed"], "label": f"reader eval, {ev['cases']} cases, false yes {ev['false_yes']}", "kind": "eval"}}
    out = []
    for c in RUBRIC:
        items = []
        for it in c["items"]:
            evs = [{"id": e, **evidence.get(e, {"ok": False, "label": f"{e} (missing)", "kind": "missing"})} for e in it["ev"]]
            items.append({"req": it["req"], "ok": all(e["ok"] for e in evs), "evidence": evs})
        out.append({"id": c["id"], "title": c["title"], "items": items, "passed": sum(i["ok"] for i in items), "total": len(items)})
    return 200, {"criteria": out, "unit_tests": {"passed": sum(r["ok"] for r in tests.values()), "total": len(tests),
                                                 "failures": [r for r in tests.values() if not r["ok"]]},
                 "samples": {"passed": sum(r["passed"] for r in samples.values()), "total": len(samples),
                             "checks": sum(len(r["checks"]) for r in samples.values()),
                             "checks_passed": sum(c["ok"] for r in samples.values() for c in r["checks"])},
                 "ms": round((time.time() - t) * 1000)}


ROUTES = {"live": r_live, "health": r_health, "simulate": r_simulate, "validate": r_validate, "samples": r_samples,
          "template": r_template, "reader": r_reader, "evals": r_evals, "rubric": r_rubric,
          "send": r_send, "feedback": r_feedback,
          "oauth_start": r_oauth_start, "oauth_callback": r_oauth_callback, "gmail": r_gmail}


def dispatch(name, method, path_qs, raw, host="", cookie=""):
    q = parse_qs(urlparse(path_qs).query)
    q["_host"], q["_sid"] = [host or ""], [gmail.cookie_sid(cookie)]  # set last, so a query string can't forge them
    if name not in ROUTES:
        return 404, {"ok": False, "error": f"unknown endpoint /api/{name}"}
    if len(raw) > MAX_BODY:
        return 413, {"ok": False, "error": "request too large (8 MB max)"}
    try:
        body = json.loads(raw or b"{}") if method == "POST" else {}
        if not isinstance(body, dict):
            return 400, {"ok": False, "error": "body must be a JSON object"}
    except ValueError:
        return 400, {"ok": False, "error": "body is not valid JSON"}
    try:
        return ROUTES[name](body, q)
    except Exception as e:  # last line of defence: the API answers, it never dies
        return 500, {"ok": False, "error": f"{type(e).__name__}: {e}"}


class Handler(BaseHTTPRequestHandler):
    """Used both by Vercel (one function per file, see api/) and the local dev server."""
    route = None

    def _send(self, code, payload, filename=None, ctype="application/json", headers=None):
        if isinstance(payload, (bytes, bytearray)):
            data = bytes(payload)
            ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if filename else ctype
        else:
            data = json.dumps(payload, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _api(self, method):
        name = self.route or urlparse(self.path).path.rstrip("/").split("/")[-1]
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "POST" else b""
        res = dispatch(name, method, self.path, raw, self.headers.get("Host", ""), self.headers.get("Cookie", ""))
        self._send(res[0], res[1], res[2] if len(res) > 2 else None, headers=res[3] if len(res) > 3 else None)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if self.route or path.startswith("/api/"):
            return self._api("GET")
        f = (ROOT / "public" / (path.lstrip("/") or "index.html")).resolve()
        if not str(f).startswith(str(ROOT / "public")) or not f.is_file():
            f = ROOT / "public" / "index.html"
        types = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}
        self._send(200, f.read_bytes(), ctype=types.get(f.suffix, "application/octet-stream"))

    def do_POST(self):
        self._api("POST")

    def log_message(self, *a):
        pass


def for_route(name):
    return type("handler", (Handler,), {"route": name})


if __name__ == "__main__":
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 3000
    print(f"Basil & Brass site on http://localhost:{port}")
    ThreadingHTTPServer(("", port), Handler).serve_forever()
