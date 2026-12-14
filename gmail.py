"""Send as the host's own Gmail via Google OAuth, and read guests' replies from its inbox (live RSVPs).

Off unless GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are set. The refresh token lives in Neon,
keyed by a hash of a random browser cookie, so only the browser that connected can send.
"""
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import parseaddr

import llm  # noqa: F401  loads .env for local dev

PROD_ORIGIN = "https://basil-brass-headcount-purvik.vercel.app"
LOCAL_ORIGIN = "http://localhost:3017"
SCOPE = "openid email https://www.googleapis.com/auth/gmail.send https://www.googleapis.com/auth/gmail.readonly"
COOKIE = "bb_gmail"
MAX_AGE = 7 * 24 * 3600  # Testing-mode Google tokens die after 7 days anyway
STATE_TTL = 600


def configured():
    return bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"))


def origin(host):
    """Only the two origins registered in Google Cloud; any other host is sent to production."""
    return LOCAL_ORIGIN if (host or "").startswith("localhost") else PROD_ORIGIN


def redirect_uri(host):
    return origin(host) + "/api/oauth_callback"


def _sign(msg):
    return hmac.new(os.environ["GOOGLE_CLIENT_SECRET"].encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def make_state(now=None):
    # shortcut: signed+expiring state, not bound to the browser; add a state cookie if login-CSRF ever matters
    t = str(int(now or time.time()))
    return f"{t}.{_sign(t)}"


def check_state(state, now=None):
    t, _, sig = str(state or "").partition(".")
    return (t.isdigit() and hmac.compare_digest(sig, _sign(t))
            and 0 <= (now or time.time()) - int(t) <= STATE_TTL)


def auth_url(host):
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"], "redirect_uri": redirect_uri(host), "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": make_state()})


def _token(fields):
    req = urllib.request.Request("https://oauth2.googleapis.com/token", method="POST",
                                 data=urllib.parse.urlencode({"client_id": os.environ["GOOGLE_CLIENT_ID"],
                                                              "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
                                                              **fields}).encode())
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read() or b"{}")
        except ValueError:
            d = {}
        raise RuntimeError(f"Google {e.code}: {d.get('error_description') or d.get('error') or e.reason}") from None


def exchange(code, host):
    """code -> (email, refresh_token). The id_token comes straight from Google over TLS, so no signature check."""
    d = _token({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri(host)})
    if not d.get("refresh_token"):
        raise RuntimeError("Google did not return a refresh token; disconnect and connect again")
    payload = d.get("id_token", "..").split(".")[1]
    email = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)) or b"{}").get("email")
    return email or "unknown", d["refresh_token"]


def new_session():
    sid = secrets.token_urlsafe(32)
    return sid, sid_hash(sid)


def sid_hash(sid):
    return hashlib.sha256(sid.encode()).hexdigest()


def cookie_sid(cookie_header):
    for part in (cookie_header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE and v:
            return v
    return None


def set_cookie(sid, host):
    secure = "" if origin(host) == LOCAL_ORIGIN else "; Secure"
    return f"{COOKIE}={sid}; Path=/; Max-Age={MAX_AGE if sid else 0}; HttpOnly; SameSite=Lax{secure}"


def access_token(refresh_token):
    return _token({"refresh_token": refresh_token, "grant_type": "refresh_token"})["access_token"]


def sender(refresh_token, from_email):
    """Returns send_one(to, subject, body) for mailer.send, refreshing the access token once per request."""
    cache = {}

    def send_one(to, subject, body):
        try:
            if "at" not in cache:
                cache["at"] = access_token(refresh_token)
            m = EmailMessage()
            m["To"], m["From"], m["Subject"] = to, from_email, subject
            m.set_content(body)
            raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
            req = urllib.request.Request("https://gmail.googleapis.com/gmail/v1/users/me/messages/send", method="POST",
                                         data=json.dumps({"raw": raw}).encode(),
                                         headers={"Authorization": f"Bearer {cache['at']}",
                                                  "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.loads(r.read() or b"{}")
                return {"ok": True, "id": d.get("id"), "thread": d.get("threadId"), "via": "gmail"}
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read() or b"{}").get("error", {}).get("message")
            except (ValueError, AttributeError):
                msg = None
            return {"ok": False, "error": f"Gmail {e.code}: {msg or e.reason}", "via": "gmail"}
        except (RuntimeError, urllib.error.URLError, TimeoutError, OSError, KeyError) as e:
            return {"ok": False, "error": f"Gmail: {e}", "via": "gmail"}
    return send_one


# ---------------- reading replies (live RSVPs) ----------------
def _api(path, token):
    req = urllib.request.Request("https://gmail.googleapis.com/gmail/v1/users/me/" + path,
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b"{}").get("error", {}).get("message")
        except (ValueError, AttributeError):
            msg = None
        raise RuntimeError(f"Gmail {e.code}: {msg or e.reason}") from None


def recent_ids(token, query, limit=50):
    """[(message_id, thread_id)] newest first."""
    d = _api("messages?" + urllib.parse.urlencode({"q": query, "maxResults": limit}), token)
    return [(m["id"], m.get("threadId")) for m in d.get("messages", [])]


def read_message(token, msg_id, full=False):
    """Headers only unless full=True: bodies are opened only for mail that belongs to a live event."""
    q = "format=full" if full else "format=metadata&metadataHeaders=From&metadataHeaders=Subject"
    m = _api(f"messages/{msg_id}?{q}", token)
    heads = {h["name"].lower(): h["value"] for h in m.get("payload", {}).get("headers", [])}
    out = {"id": msg_id, "thread": m.get("threadId"), "from": parseaddr(heads.get("from", ""))[1].strip().lower(),
           "subject": heads.get("subject", ""), "time": int(m.get("internalDate") or 0) / 1000}
    if full:
        out["text"] = reply_text(_body(m.get("payload", {})) or m.get("snippet", ""))
    return out


def _b64url(data):
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _body(payload):
    """The text/plain part, else the text/html part as text."""
    found = {}

    def walk(part):
        mt, data = part.get("mimeType", ""), (part.get("body") or {}).get("data")
        if data and mt in ("text/plain", "text/html"):
            found.setdefault(mt, _b64url(data))
        for c in part.get("parts") or []:
            walk(c)
    walk(payload)
    if "text/plain" in found:
        return found["text/plain"]
    h = re.sub(r"(?is)<(script|style).*?</\1>", "", found.get("text/html", ""))
    h = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|blockquote)>", "\n", h)
    h = re.sub(r"(?is)<blockquote.*", "", h)  # quoted original in html mail
    return html.unescape(re.sub(r"<[^>]+>", "", h))


_CUT = re.compile(r"^\s*(>|-{2,}\s*original message|_{5,}|from:\s|sent from my|get outlook for)", re.I)


def reply_text(text):
    """Only what the guest wrote: drop the quoted invitation (it says 'yes / no' and 'vegetarian'), signatures, etc."""
    lines, out = str(text or "").replace("\r", "").split("\n"), []
    for i, line in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if _CUT.match(line) or line.strip() == "--" or (re.match(r"^\s*On\b", line) and ("wrote" in line or "wrote:" in nxt)):
            break
        out.append(line)
    return "\n".join(out).strip()[:2000]
