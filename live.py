"""Live RSVPs: real emails on the real clock.

start():  validate the sheet, save the event in Neon, email every guest from the owner's Gmail right away.
tick():   read new replies from that Gmail inbox, rebuild the event from its stored replies at minutes-since-upload,
          and send every email that has come due (clarify, reminder, waitlist, escalation, final headcount) once.
loop():   ticks every few seconds while any event is open, then hands over to a fresh invocation of itself.
          One ticker at a time (a lease row in Neon); page polls and a GitHub schedule restart it if it stops.

Serverless keeps nothing in memory, so the event is rebuilt every tick: the engine is deterministic given the
replies, and each reply's read (Gemini or rules) is stored once, so a rebuild never re-reads it differently.
"""
import re
import time
import urllib.request
import uuid

import app
import gmail
import parse
import store

MAX_WINDOW = 180          # minutes; the brief expects the report "within two hours of the upload"
MAX_GUESTS = 120          # the brief's biggest event
PER_TICK = 25             # sends per tick, so one tick stays well inside the function time limit
LISTEN_AFTER_CLOSE = 30   # minutes after close we still read host corrections ("G004 | ATTENDING | 2")
TICK_EVERY = 10           # seconds between ticks inside one loop invocation
LOOP_SECONDS = 240        # one invocation's share of the loop (function limit is 300 s)
PLACEHOLDER = re.compile(r"@(?:[^@]*\.)?(?:example\.(?:com|org|net)|test|invalid|localhost|example)$", re.I)


def _decode(input_):
    from web import _xlsx  # lazy: web imports this module
    return _xlsx(input_)


def _owner():
    return store.get_gmail(store.OWNER) if gmail.configured() else None


def daily_left():
    from web import SHARED_DAILY
    used = store.sent_today("gmail-shared")
    return 0 if used is None else max(0, SHARED_DAILY - used)


# ---------------- start ----------------
def start(input_, host=""):
    """-> (http_status, result). Nothing is emailed unless the sheet is valid and live mode is possible."""
    acct = _owner()
    if not acct:
        return 503, {"ok": False, "error": "Real email is off right now: the sender Gmail isn't connected. Use Run the event to simulate."}
    e, res = app.start(_decode(input_))
    if e is None:  # bad sheet: tell the host for real (if there is a real host address), never the guests
        sent = _send_now(acct, [m for m in res.get("outbox", []) if not PLACEHOLDER.search(m["to"])])
        return 422, {**res, "ok": False, "host_emailed": sent}
    real = [g for g in e.guests if not PLACEHOLDER.search(g["email"])]
    problems = []
    if e.close_at > MAX_WINDOW:
        problems.append(f"For a live run the RSVP window must be {MAX_WINDOW} minutes or less (this sheet says {e.close_at:g}).")
    if len(e.guests) > MAX_GUESTS:
        problems.append(f"A live run takes at most {MAX_GUESTS} guests (this sheet has {len(e.guests)}).")
    if not real:
        problems.append("Every guest address is a placeholder (like @example.com), so there is no one to email. "
                        "Put real addresses in the Guests sheet, or use Run the event to simulate.")
    if len(real) + 3 > daily_left():
        problems.append(f"Today's email allowance is nearly used up ({daily_left()} left), so a live run can't start. Try again tomorrow.")
    if problems:
        return 422, {"ok": False, "event_id": res["event_id"], "errors": problems, "warnings": res["warnings"]}
    id_ = uuid.uuid4().hex[:12]
    if not store.live_create(id_, time.time(), res["event_id"], input_, {"replies": [], "sent": {}, "threads": []}):
        return 503, {"ok": False, "error": "Couldn't save the event (database unavailable), so nothing was sent. Try again."}
    run_once(host)  # sends the invitations now (or the running loop does within seconds)
    kick(host)
    return 201, status(id_)


def _send_now(acct, msgs):
    if not msgs:
        return []
    send_one = gmail.sender(acct[1], acct[0])
    out = [{"to": m["to"], "subject": m["subject"], "kind": m.get("kind"), "via": "gmail-shared",
            **send_one(m["to"], m["subject"], m["body"])} for m in msgs[:5]]
    store.log_emails(out)
    return out


# ---------------- the clock ----------------
def _minutes(row, t=None):
    return max(0.0, ((t or time.time()) - row["started"]) / 60.0)


def rebuild(row, now):
    """The event as it stands `now` minutes after upload, from the sheet and the stored replies."""
    e, res = app.start(_decode(row["input"]))
    if e is None:
        return None, res
    for r in sorted(row["state"].get("replies", []), key=lambda r: r["at"]):
        e.receive(r["from"], r["text"], r["at"], parsed=r.get("parsed"))
    e.advance(now)
    return e, res


def _key(m):
    return f"{m['kind']}|{m['to']}|{m['subject']}|{m['at']}"


def _assign(rows, msg):
    """Which live event a reply belongs to: same Gmail thread first, else the newest event that knows the sender."""
    for row in rows:
        if msg["thread"] and msg["thread"] in row["state"].get("threads", []):
            return row
    knows = [r for r in rows if msg["from"] in _addresses(r)]
    tagged = [r for r in knows if f"[{r['event_id']}]".lower() in msg["subject"].lower()]
    return (tagged or knows or [None])[0]


def _addresses(row):
    if "addresses" not in row:
        e, _ = rebuild(row, 0)
        row["addresses"] = set() if e is None else {g["email"] for g in e.guests} | {e.ev["host_email"]}
    return row["addresses"]


def read_inbox(acct, rows, token):
    """Pull replies that arrived since the oldest open event started; store each once, with its read."""
    since = int(min(r["started"] for r in rows)) - 60
    ours = {i for r in rows for i in r["state"].get("msg_ids", [])}  # what the agent itself sent
    ids = gmail.recent_ids(token, f"after:{since} -in:trash", limit=100)
    new = store.live_unseen([i for i, _ in ids if i not in ours])
    if not new:
        return 0
    got = 0
    for msg_id in reversed(new):  # oldest first, so replies keep their order
        msg = gmail.read_message(token, msg_id)
        row = _assign(rows, msg)
        if row is not None and msg["from"] == acct[0].lower() and f"[{row['event_id']}]".lower() not in msg["subject"].lower():
            row = None  # the owner's own unrelated mail; owner-as-guest replies keep the event tag in "Re: [EV-01] ..."
        if row is not None and msg["time"] >= row["started"] - 60:
            msg = gmail.read_message(token, msg_id, full=True)
            host = msg["from"] == rebuild(row, 0)[0].ev["host_email"]
            row["state"]["replies"].append({"msg_id": msg_id, "from": msg["from"], "text": msg["text"],
                                            "at": round(_minutes(row, msg["time"]), 2), "subject": msg["subject"][:200],
                                            "parsed": None if host else parse.parse(msg["text"])})
            row["dirty"] = True
            got += 1
    for row in rows:  # save the replies before marking them seen, so a crash can't lose one
        if row.pop("dirty", False):
            store.live_save(row["id"], row["state"], False)
    store.live_mark_seen(new)
    return got


def tick():
    """One pass over every open event. Returns how many are still open."""
    rows = store.live_open()
    if not rows:
        return 0
    acct = _owner()
    if not acct:
        for row in rows:
            row["state"]["error"] = "The sender Gmail isn't connected, so the run is paused. Reconnect Gmail to continue."
            store.live_save(row["id"], row["state"], False)
        return len(rows)
    try:
        token = gmail.access_token(acct[1])
    except RuntimeError as ex:
        if "invalid_grant" in str(ex) or "expired or revoked" in str(ex):
            store.delete_gmail(store.OWNER)
        return len(rows)
    inbox_error = None
    try:
        read_inbox(acct, rows, token)
    except RuntimeError as ex:
        inbox_error = (f"Can't read replies yet ({str(ex).rstrip('.')}). The site owner needs to reconnect Gmail (with read access)."
                       if "403" in str(ex) or "insufficient" in str(ex).lower() else f"Couldn't read the inbox this time: {ex}")
    budget, open_ = min(PER_TICK, daily_left()), 0
    send_one = gmail.sender(acct[1], acct[0])
    for row in rows:
        state, now = row["state"], _minutes(row)
        e, _ = rebuild(row, now)
        if e is None:
            store.live_save(row["id"], {**state, "error": "The saved sheet no longer validates."}, True)
            continue
        sent, logs = state.setdefault("sent", {}), []
        for m in e.outbox:
            k = _key(m)
            if k in sent:
                continue
            if PLACEHOLDER.search(m["to"]):
                sent[k] = {**_brief(m), "ok": False, "skipped": "placeholder address, not emailed"}
                continue
            if budget <= 0:
                break
            r = send_one(m["to"], m["subject"], m["body"])
            budget -= 1
            sent[k] = {**_brief(m), "ok": r["ok"], "error": r.get("error"), "sent_minute": round(now, 2)}
            if r.get("thread"):
                state.setdefault("threads", []).append(r["thread"])
            if r.get("id"):
                state.setdefault("msg_ids", []).append(r["id"])
            logs.append({**_brief(m), "event_id": row["event_id"], "via": "gmail-shared", **r})
        store.log_emails(logs)
        state["inbox_error"] = inbox_error
        waiting = any(_key(m) not in sent for m in e.outbox)
        state["error"] = ("Today's email allowance has run out, so the remaining emails wait until it frees up."
                          if waiting and daily_left() <= 0 else None)
        done = e.closed and now > e.close_at + LISTEN_AFTER_CLOSE and all(_key(m) in sent for m in e.outbox)
        store.live_save(row["id"], state, done)
        open_ += not done
    return open_


def _brief(m):
    return {"to": m["to"], "subject": m["subject"], "kind": m["kind"], "at": m["at"]}


# ---------------- who runs the clock ----------------
def run_once(host=""):
    """Tick now if no loop is running (used by uploads and page polls)."""
    if not store.lease_take(90):
        return False
    try:
        tick()
    finally:
        store.lease_release()
    return True


def loop(host=""):
    if not store.lease_take(LOOP_SECONDS + 50):
        return {"ok": True, "running": "another ticker holds the lease"}
    t0, open_, n = time.time(), 0, 0
    try:
        while True:
            open_ = tick()
            n += 1
            if not open_ or time.time() - t0 > LOOP_SECONDS:
                break
            time.sleep(TICK_EVERY)
    finally:
        store.lease_release()
    if open_:
        kick(host)
    return {"ok": True, "ticks": n, "open": open_}


def kick(host=""):
    """Start a loop in a fresh invocation without waiting for it (it carries on after we hang up)."""
    try:
        urllib.request.urlopen(urllib.request.Request(gmail.origin(host) + "/api/live?op=loop", data=b"{}", method="POST",
                                                      headers={"Content-Type": "application/json",
                                                               "User-Agent": "basil-brass-ticker"}), timeout=2)
    except Exception:  # noqa: BLE001  a timeout is the expected outcome: the loop is running
        pass


# ---------------- what the page shows ----------------
def status(id_, host=""):
    row = store.live_get(id_)
    if row is None:
        return {"ok": False, "error": "No live run with that id."}
    if not row["done"] and store.lease_free():  # nobody is ticking: tick here and restart the loop
        run_once(host)
        kick(host)
        row = store.live_get(id_) or row
    now = _minutes(row)
    e, res = rebuild(row, now)
    if e is None:
        return {"ok": False, "id": id_, "errors": res.get("errors")}
    sent = row["state"].get("sent", {})
    due_next = [t for t in e.reminder_times if t > now] + ([e.close_at] if not e.closed else [])
    return {"ok": True, "id": id_, "event": e.ev, "minute": round(now, 1), "close_at": e.close_at, "closed": e.closed,
            "done": row["done"], "next_minute": min(due_next) if due_next else None,
            "sender": (_owner() or ("", ""))[0],
            "guests": [{k: g[k] for k in ("guest_id", "name", "email", "vip", "state", "status", "plus_ones", "dietary", "reminders")}
                       for g in e.guests],
            "replies": [{k: r.get(k) for k in ("from", "at", "text", "parsed")} for r in row["state"].get("replies", [])],
            "emails": sorted(sent.values(), key=lambda m: (m["at"], m["to"])),
            "pending": [_brief(m) for m in e.outbox if _key(m) not in sent],
            "final": e.final, "error": row["state"].get("error"), "inbox_error": row["state"].get("inbox_error")}
