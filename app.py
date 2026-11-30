"""Basil & Brass headcount app.

CLI:
  python app.py validate roster.xlsx
  python app.py run roster.xlsx [replies.json]        # whole event, instantly; prints JSON outbox
  python app.py serve [--port 8000]                   # HTTP API + upload page, real-time clock
replies.json: [{"at": <minutes after upload>, "from": "<email or guest_id>", "text": "..."}]
Sheets in separate files: python app.py run event.xlsx guests.xlsx [replies.json]
"""
import base64
import json
import sys
import threading
import time
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import llm
import roster
from engine import Event

MAX_REPLIES = 2000


def start(data, now=0.0):
    """Validate a roster and, only if it is clean, email every guest. Returns (Event | None, result)."""
    ev, guests, errors, warnings = roster.load(data)
    eid = (ev or {}).get("event_id") or "NO-EVENT-ID"
    if errors:
        host = (ev or {}).get("host_email", "")
        emails = []
        if host and roster.EMAIL_RE.match(host):
            emails.append({"at": now, "to": host, "kind": "roster_error", "guest_id": None,
                           "subject": f"[{eid}] Guest list problem - nothing was sent",
                           "body": "We could not start RSVPs because the uploaded file has problems:\n"
                                   + "".join(f"- {e}\n" for e in errors)
                                   + "\nNo guest has been emailed. Please fix the file and upload it again.\n"})
        return None, {"ok": False, "event_id": eid, "errors": errors, "warnings": warnings, "outbox": emails}
    e = Event(ev, guests, now)
    return e, {"ok": True, "event_id": eid, "errors": [], "warnings": warnings}


def snapshot(e, res):
    if e is None:
        return res
    return {**res, "closed": e.closed, "close_at_minute": e.close_at, "final": e.final, "outbox": e.outbox,
            "event": e.ev, "feedback": e.feedback, "reader": "gemini" if llm.available() else "rules",
            "guests": [{**{k: g[k] for k in ("guest_id", "name", "email", "vip", "state", "status", "plus_ones", "dietary",
                                              "reminders", "clarified", "stopped")},
                        "replies": g["replies"]} for g in e.guests],
            "log": e.log}


def _norm_reply(r):
    if not isinstance(r, dict):
        raise ValueError(f"each reply must be an object, got {type(r).__name__}")
    sender = r.get("from") or r.get("email") or r.get("sender") or r.get("guest_id")
    text = r.get("text", r.get("body", r.get("message", "")))
    at = r.get("at", r.get("minute", r.get("minutes", 0)))
    try:
        at = float(at)
    except (TypeError, ValueError):
        raise ValueError(f"reply 'at' must be minutes as a number, got {at!r}")
    return sender, "" if text is None else str(text), at


def simulate(data, replies=(), host_messages=()):
    """Run a whole event at once: upload at minute 0, replies at their minute, close at the window.
    host_messages: corrections the host sends after reading the report, [{"text": "G004 | ATTENDING | 2"}]."""
    note = None
    if not isinstance(replies, list):
        replies, note = [], "Replies ignored: expected a list."
    elif len(replies) > MAX_REPLIES:  # shortcut: hard cap keeps one request inside the serverless time limit
        replies, note = replies[:MAX_REPLIES], f"Only the first {MAX_REPLIES} replies were processed."
    e, res = start(data)
    if note:
        res["warnings"].append(note)
    if e is None:
        return res
    llm.prefetch(str((r or {}).get("text", (r or {}).get("body", ""))) for r in replies if isinstance(r, dict))
    try:
        rs = sorted((_norm_reply(r) for r in (replies or [])), key=lambda r: r[2])
    except ValueError as ex:
        res["warnings"].append(f"Replies ignored: {ex}")
        rs = []
    for sender, text, at in rs:
        e.receive(sender, text, at)
    e.advance(max([e.close_at] + [r[2] for r in rs]))
    for i, h in enumerate(host_messages or []):
        text = h.get("text", "") if isinstance(h, dict) else str(h)
        res.setdefault("host_results", []).append(e.receive(e.ev["host_email"], text, e.close_at + 1 + i))
    return snapshot(e, res)


# ---------------- HTTP ----------------
EVENTS, LOCK = {}, threading.Lock()  # event_id -> (Event, result, t0 seconds, manual_clock)

PAGE = b"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Basil &amp; Brass RSVP</title><body style="font-family:system-ui;max-width:640px;margin:40px auto;padding:0 16px">
<h1>Upload a guest list</h1><form method=post action=/events enctype=multipart/form-data>
<label>Roster (.xlsx) <input type=file name=file accept=.xlsx required></label> <button>Start RSVPs</button></form>
<p>The host gets the final headcount by email when the RSVP window closes.</p>"""


def _minutes(t0):
    return (time.time() - t0) / 60.0


class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        b = json.dumps(obj, indent=2, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    def _file(self, body):
        """xlsx bytes from multipart, JSON {"xlsx_base64": ...}, or a raw body."""
        ctype = self.headers.get("Content-Type", "")
        if ctype.startswith("multipart/"):
            msg = BytesParser().parsebytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body)
            for part in msg.iter_parts() if msg.is_multipart() else []:
                if part.get_filename() or part.get_param("name", header="content-disposition") == "file":
                    return part.get_payload(decode=True) or b""
            return b""
        if ctype.startswith("application/json"):
            return base64.b64decode(json.loads(body or b"{}").get("xlsx_base64", ""))
        return body

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/")
        if path == "":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            return self.wfile.write(PAGE)
        if path == "/health":
            return self._json(200, {"ok": True})
        parts = path.strip("/").split("/")
        if len(parts) == 2 and parts[0] == "events":
            with LOCK:
                item = EVENTS.get(parts[1])
                if not item:
                    return self._json(404, {"ok": False, "error": f"no event {parts[1]}"})
                e, res, t0, manual = item
                if not manual:
                    e.advance(_minutes(t0))
                return self._json(200, snapshot(e, res))
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        try:
            self._post()
        except Exception as ex:  # last line of defence: report, keep serving
            self._json(400, {"ok": False, "error": f"{type(ex).__name__}: {ex}"})

    def _post(self):
        url = urlparse(self.path)
        path, body = url.path.rstrip("/"), self._body()
        parts = path.strip("/").split("/")
        if path == "/simulate":
            d = json.loads(body or b"{}")
            data = base64.b64decode(d.get("xlsx_base64", ""))
            return self._json(200, simulate(data, d.get("replies") or [], d.get("host_messages") or []))
        if path == "/events":
            manual = "clock=manual" in (url.query or "")
            e, res = start(self._file(body))
            if e is None:
                return self._json(422, res)
            with LOCK:
                EVENTS[res["event_id"]] = (e, res, time.time(), manual)  # re-upload replaces the run
                return self._json(201, snapshot(e, res))
        if len(parts) == 3 and parts[0] == "events" and parts[2] in ("replies", "tick"):
            d = json.loads(body or b"{}")
            with LOCK:
                item = EVENTS.get(parts[1])
                if not item:
                    return self._json(404, {"ok": False, "error": f"no event {parts[1]}"})
                e, res, t0, manual = item
                now = float(d["at"]) if manual and "at" in d else _minutes(t0)
                if parts[2] == "tick":
                    e.advance(now)
                    return self._json(200, snapshot(e, res))
                sender, text, _ = _norm_reply({**d, "at": now})
                out = e.receive(sender, text, now)
                return self._json(200, {**out, "closed": e.closed})
        self._json(404, {"ok": False, "error": "not found"})

    def log_message(self, *a):
        pass


def _ticker():
    while True:
        time.sleep(5)
        with LOCK:
            for e, _, t0, manual in EVENTS.values():
                if not manual:
                    try:
                        e.advance(_minutes(t0))
                    except Exception as ex:
                        e.log.append({"error": repr(ex)})


def main(argv):
    if len(argv) >= 2 and argv[0] in ("run", "validate"):
        paths = [a for a in argv[1:] if a.lower().endswith(".xlsx")] or argv[1:2]
        try:
            blobs = [(p, open(p, "rb").read()) for p in paths]
        except OSError as ex:
            print(json.dumps({"ok": False, "errors": [f"Cannot open {ex.filename}: {ex.strerror}"]}))
            return 2
        data = blobs[0][1] if len(blobs) == 1 else blobs
        if argv[0] == "validate":
            ev, guests, errors, warnings = roster.load(data)
            print(json.dumps({"ok": not errors, "errors": errors, "warnings": warnings, "guests": len(guests)}, indent=2))
            return 0 if not errors else 1
        replies = []
        rfile = next((a for a in argv[2:] if a not in paths), None)
        if rfile:
            try:
                replies = json.load(open(rfile))
            except (OSError, ValueError) as ex:
                print(json.dumps({"ok": False, "errors": [f"Cannot read replies file: {ex}"]}))
                return 2
        out = simulate(data, replies if isinstance(replies, list) else replies.get("replies", []))
        print(json.dumps(out, indent=2, default=str))
        return 0 if out["ok"] else 1
    if argv[:1] == ["serve"]:
        port = int(argv[argv.index("--port") + 1]) if "--port" in argv else 8000
        threading.Thread(target=_ticker, daemon=True).start()
        print(f"Basil & Brass on http://localhost:{port}")
        ThreadingHTTPServer(("", port), Handler).serve_forever()
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
