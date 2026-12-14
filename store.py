"""Neon Postgres storage for host corrections (the shared feedback inbox) and the email send log.

Off unless DATABASE_URL is set. Every call is best-effort: a database outage never breaks a run.
"""
import json
import os
import ssl
from urllib.parse import unquote, urlparse

import llm  # noqa: F401  loads .env for local dev

SCHEMA = """
CREATE TABLE IF NOT EXISTS corrections (id serial PRIMARY KEY, created_at timestamptz DEFAULT now(),
  event_id text, guest_id text, host_status text, host_count int, system_status text, replies jsonb);
CREATE TABLE IF NOT EXISTS email_log (id serial PRIMARY KEY, created_at timestamptz DEFAULT now(),
  event_id text, kind text, recipient text, subject text, ok boolean, provider_id text, error text);
CREATE TABLE IF NOT EXISTS gmail_accounts (sid_hash text PRIMARY KEY, created_at timestamptz DEFAULT now(),
  email text, refresh_token text);
ALTER TABLE email_log ADD COLUMN IF NOT EXISTS via text;
CREATE TABLE IF NOT EXISTS live_events (id text PRIMARY KEY, created_at timestamptz DEFAULT now(),
  started double precision, event_id text, input jsonb, state jsonb, done boolean DEFAULT false);
CREATE TABLE IF NOT EXISTS live_seen (msg_id text PRIMARY KEY, created_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS live_lease (name text PRIMARY KEY, until timestamptz);
"""
LAST_ERROR = {"error": None}
_READY = {"schema": False}


def configured():
    return bool(os.environ.get("DATABASE_URL"))


def _connect():
    import pg8000.native
    u = urlparse(os.environ["DATABASE_URL"])
    return pg8000.native.Connection(user=unquote(u.username or ""), password=unquote(u.password or ""),
                                    host=u.hostname.replace("-pooler.", "."), port=u.port or 5432, database=u.path.lstrip("/"),
                                    ssl_context=ssl.create_default_context(), timeout=8)


def _run(fn):
    if not configured():
        return None
    try:
        try:
            con = _connect()
        except Exception:  # noqa: BLE001  Neon's free tier sleeps when idle; the first connect can time out
            con = _connect()
        try:
            if not _READY["schema"]:  # once per process; the ALTER takes a table lock
                for stmt in filter(str.strip, SCHEMA.split(";")):
                    con.run(stmt)
                _READY["schema"] = True
            return fn(con)
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001  storage is optional; report, never raise
        LAST_ERROR["error"] = f"{type(e).__name__}: {e}"[:300]
        return None


def save_corrections(items):
    def f(con):
        for i in items:
            con.run("INSERT INTO corrections (event_id, guest_id, host_status, host_count, system_status, replies) "
                    "VALUES (:e, :g, :s, :n, :ss, CAST(:r AS jsonb))", e=i["event_id"], g=i["guest_id"],
                    s=i["host_status"], n=i["host_count"], ss=i["system_status"], r=json.dumps(i["replies"]))
        return len(items)
    return _run(f) if items else 0


def list_corrections(limit=200):
    def f(con):
        rows = con.run("SELECT id, created_at, event_id, guest_id, host_status, host_count, system_status, replies "
                       "FROM corrections ORDER BY id DESC LIMIT :n", n=limit)
        keys = ("id", "created_at", "event_id", "guest_id", "host_status", "host_count", "system_status", "replies")
        return [dict(zip(keys, r)) for r in rows]
    return _run(f)


def log_emails(rows):
    def f(con):
        for r in rows:
            con.run("INSERT INTO email_log (event_id, kind, recipient, subject, ok, provider_id, error, via) "
                    "VALUES (:e, :k, :t, :s, :ok, :p, :err, :v)", v=r.get("via"), e=r.get("event_id"), k=r.get("kind"), t=r["to"],
                    s=r.get("subject"), ok=r["ok"], p=r.get("id"), err=r.get("error"))
        return len(rows)
    return _run(f) if rows else 0


def ping():
    return _run(lambda con: con.run("SELECT 1")[0][0] == 1) is True


# shortcut: refresh token stored as plain text in Neon (server-only); encrypt at rest if more people use this
def save_gmail(sid_hash, email, refresh_token):
    return _run(lambda con: con.run("INSERT INTO gmail_accounts (sid_hash, email, refresh_token) VALUES (:h, :e, :t) "
                                    "ON CONFLICT (sid_hash) DO UPDATE SET email = :e, refresh_token = :t, created_at = now()",
                                    h=sid_hash, e=email, t=refresh_token) or True)


def get_gmail(sid_hash):
    """-> (email, refresh_token) or None (not connected, or the database is down)."""
    rows = _run(lambda con: con.run("SELECT email, refresh_token FROM gmail_accounts WHERE sid_hash = :h", h=sid_hash))
    # no age cut-off: Google decides when a token dies (7 days in Testing mode), and r_send drops dead ones
    return tuple(rows[0]) if rows else None


def delete_gmail(sid_hash):
    return _run(lambda con: con.run("DELETE FROM gmail_accounts WHERE sid_hash = :h", h=sid_hash) or True)


OWNER = "owner"  # the row whose Gmail sends for every visitor


def sent_today(via):
    """Successful sends with this transport in the last 24 hours; None if the database is down (callers fail closed)."""
    rows = _run(lambda con: con.run("SELECT count(*) FROM email_log WHERE via = :v AND ok "
                                    "AND created_at > now() - interval '1 day'", v=via))
    return rows[0][0] if rows else None


# ---------------- live RSVPs ----------------
LIVE_KEYS = ("id", "started", "event_id", "input", "state", "done")


def _live_rows(rows):
    return [dict(zip(LIVE_KEYS, r)) for r in rows or []]


def live_create(id_, started, event_id, input_, state):
    return _run(lambda con: con.run("INSERT INTO live_events (id, started, event_id, input, state) "
                                    "VALUES (:i, :s, :e, CAST(:inp AS jsonb), CAST(:st AS jsonb))", i=id_, s=started,
                                    e=event_id, inp=json.dumps(input_), st=json.dumps(state)) or True)


def live_get(id_):
    rows = _live_rows(_run(lambda con: con.run(f"SELECT {', '.join(LIVE_KEYS)} FROM live_events WHERE id = :i", i=id_)))
    return rows[0] if rows else None


def live_open():
    """Events still running, newest first; None if the database is down."""
    rows = _run(lambda con: con.run(f"SELECT {', '.join(LIVE_KEYS)} FROM live_events WHERE NOT done "
                                    "AND created_at > now() - interval '1 day' ORDER BY started DESC"))
    return None if rows is None else _live_rows(rows)


def live_save(id_, state, done):
    return _run(lambda con: con.run("UPDATE live_events SET state = CAST(:st AS jsonb), done = :d WHERE id = :i",
                                    i=id_, st=json.dumps(state), d=done) or True)


def live_unseen(ids):
    """Of these Gmail message ids, the ones not handled yet; None if the database is down."""
    if not ids:
        return []
    rows = _run(lambda con: con.run("SELECT msg_id FROM live_seen WHERE msg_id = ANY(CAST(:m AS text[]))", m=list(ids)))
    return None if rows is None else [i for i in ids if i not in {r[0] for r in rows}]


def live_mark_seen(ids):
    def f(con):
        for m in ids:
            con.run("INSERT INTO live_seen (msg_id) VALUES (:m) ON CONFLICT DO NOTHING", m=m)
        return True
    return _run(f) if ids else True


def lease_take(seconds):
    """One ticker at a time across all serverless instances. True if this caller now holds the lease."""
    rows = _run(lambda con: con.run(
        "INSERT INTO live_lease (name, until) VALUES ('tick', now() + make_interval(secs => :s)) "
        "ON CONFLICT (name) DO UPDATE SET until = EXCLUDED.until WHERE live_lease.until < now() RETURNING name", s=seconds))
    return bool(rows)


def lease_release():
    return _run(lambda con: con.run("UPDATE live_lease SET until = now() - interval '1 second' WHERE name = 'tick'") or True)


def lease_free():
    rows = _run(lambda con: con.run("SELECT until < now() FROM live_lease WHERE name = 'tick'"))
    return rows is not None and (not rows or rows[0][0])
