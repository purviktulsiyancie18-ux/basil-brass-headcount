"""Send outbox emails through Resend. Off unless RESEND_API_KEY is set; failures come back per email."""
import json
import os
import urllib.error
import urllib.request

import llm  # noqa: F401  loads .env for local dev
import roster

MAX_PER_REQUEST = 10  # shortcut: public page with no login, so cap each send; add auth before raising it
DEFAULT_FROM = "Basil & Brass <onboarding@resend.dev>"  # Resend test sender: only delivers to the account owner


def configured():
    return bool(os.environ.get("RESEND_API_KEY"))


def send_one(to, subject, body):
    req = urllib.request.Request(
        "https://api.resend.com/emails", method="POST",
        data=json.dumps({"from": os.environ.get("RESEND_FROM") or DEFAULT_FROM, "to": [to],
                         "subject": subject, "text": body}).encode(),
        headers={"Authorization": f"Bearer {os.environ['RESEND_API_KEY']}", "Content-Type": "application/json",
                 "User-Agent": "basil-brass-headcount"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return {"ok": True, "id": json.loads(r.read() or b"{}").get("id"), "via": "resend"}
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b"{}").get("message")
        except ValueError:
            msg = None
        return {"ok": False, "error": f"Resend {e.code}: {msg or e.reason}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"ok": False, "error": f"could not reach Resend: {e}"}


def send(emails, send_one=None):
    """emails: [{"to", "subject", "body", "kind"?, "event_id"?}] -> per-email results (never raises).
    send_one: another transport (Gmail); default Resend."""
    send_one = send_one or globals()["send_one"]
    out = []
    for m in emails[:MAX_PER_REQUEST]:
        to = str((m or {}).get("to") or "").strip()
        base = {"to": to, "subject": str(m.get("subject") or "")[:300], "kind": m.get("kind"), "event_id": m.get("event_id")}
        if not roster.EMAIL_RE.match(to):
            out.append({**base, "ok": False, "error": "not a valid email address"})
            continue
        out.append({**base, **send_one(to, base["subject"], str(m.get("body") or "")[:20000])})
    return out
