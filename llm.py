"""Optional LLM reader for guest replies. Returns a validated dict, or None (caller falls back to rules).

Off unless GEMINI_API_KEY is set (same provider as the other ai-builds repos). Any failure -
network, timeout, bad JSON, out-of-range values - returns None; the app never stops on the model.
"""
import json
import os
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TIMEOUT_MS = 15000

PROMPT = """You read RSVP replies for a client dinner. Reply with JSON only:
{"intent": "yes|no|maybe|none", "optout": <true if they ask not to be emailed>, "plus_ones": <int people the guest brings, 0 if none or not attending>,
 "dietary": {"<label>": <people count>}, "confidence": <0..1>}
intent: yes = attending; no = not attending (also when they only ask to be left alone); maybe = unsure or contradictory;
none = no answer about attending (e.g. only a dietary note).
dietary labels only from: jain, vegan, eggetarian, vegetarian, gluten-free, nut allergy, dairy-free,
seafood allergy, halal, kosher, diabetic. "non-veg" is not a requirement. Ignore quoted earlier emails.
Reply: <<<{reply}>>>"""

INTENTS = {"yes", "no", "maybe", "none"}
ENABLED = True  # process default; tests switch it off so results are deterministic
_tl = threading.local()  # per-request override, so one request can't flip the reader for another
CACHE, STATUS = {}, {"calls": 0, "failures": 0, "last_error": None}
FAILED = {}  # text -> time of last failure; retried after RETRY_S, so one timeout is not remembered forever
RETRY_S = 60
_env = Path(__file__).parent / ".env"
if _env.exists():  # local dev only; on Vercel the key comes from project env vars
    for line in _env.read_text().splitlines():
        k, _, v = line.partition("=")
        if k.strip() and v.strip():
            os.environ.setdefault(k.strip(), v.strip())


def configured():
    return bool(os.environ.get("GEMINI_API_KEY")) and os.environ.get("OFFLINE") != "1"


def available():
    return getattr(_tl, "enabled", ENABLED) and configured()


def set_enabled(flag):
    """Set the reader for this thread; returns the previous value to restore."""
    prev = getattr(_tl, "enabled", None)
    if flag is None:
        _tl.__dict__.pop("enabled", None)
    else:
        _tl.enabled = bool(flag)
    return prev


def classify(text):
    if not available():
        return None
    key = str(text)[:4000]
    if key not in CACHE and time.time() - FAILED.get(key, 0) > RETRY_S:
        _keep(key, _call(key))
    return CACHE.get(key)


def _keep(key, result):
    if result is None:
        FAILED[key] = time.time()
    else:
        CACHE[key] = result
        FAILED.pop(key, None)


def prefetch(texts):
    """Read many replies in parallel so a 120-guest event fits inside one serverless request."""
    if not available():
        return
    todo = [t for t in {str(t)[:4000] for t in texts if str(t).strip()} - set(CACHE)
            if time.time() - FAILED.get(t, 0) > RETRY_S]
    if todo:
        with ThreadPoolExecutor(max_workers=16) as pool:
            for t, r in zip(todo, pool.map(_call, todo)):
                _keep(t, r)


def _call(text):
    STATUS["calls"] += 1
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                              http_options=types.HttpOptions(timeout=TIMEOUT_MS))
        resp = client.models.generate_content(
            model=os.environ.get("LLM_MODEL", "gemini-3.8-flash"),
            contents=PROMPT.replace("{reply}", text),
            config={"temperature": 0, "response_mime_type": "application/json",
                    "thinking_config": {"thinking_budget": 0}},
        )
        out = validate(json.loads(resp.text))
        if out is None:
            raise ValueError("model reply failed schema check")
        return out
    except Exception as e:
        STATUS["failures"] += 1
        STATUS["last_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        return None


def validate(d):
    """Schema guard on model output. Returns cleaned dict or None."""
    from parse import LABELS, MAX_PLUS_ONES
    if not isinstance(d, dict) or d.get("intent") not in INTENTS:
        return None
    p = d.get("plus_ones", 0)
    if not isinstance(p, int) or isinstance(p, bool) or p < 0:
        return None
    diet = d.get("dietary") or {}
    if not isinstance(diet, dict):
        return None
    party = 1 + p
    diet = {k: min(int(v), party) for k, v in diet.items()
            if k in LABELS and isinstance(v, int) and not isinstance(v, bool) and v > 0}
    intent = d["intent"]
    if intent == "yes" and p > MAX_PLUS_ONES:
        intent = "maybe"
    if intent != "yes":
        p = 0
    conf = d.get("confidence", 0.5)
    conf = float(conf) if isinstance(conf, (int, float)) and not isinstance(conf, bool) else 0.5
    return {"intent": intent, "plus_ones": p, "optout": d.get("optout") is True, "dietary": diet, "confidence": max(0.0, min(conf, 1.0))}
