"""System checks shared by the test suite and the website: run a sample case and grade it."""
import io
import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app  # noqa: E402
import llm  # noqa: E402

SAMPLES = ROOT / "samples"


def cases():
    return json.loads((SAMPLES / "cases.json").read_text())


def _final(out):
    f = [m for m in out.get("outbox", []) if m["subject"].endswith("Final headcount")]
    if len(f) != 1:
        return None, None, None
    body = f[0]["body"]
    lines = {}
    for l in body.splitlines():
        parts = [p.strip() for p in l.split("|")]
        if len(parts) == 3:
            lines[parts[0]] = [parts[1], int(parts[2])]
    total = int(body.split("Total headcount: ")[1].split()[0])
    diet = {}
    if "Dietary requirements:\n" in body:
        for l in body.split("Dietary requirements:\n")[1].split("\n\n")[0].splitlines():
            if ": " in l:
                k, v = l.rsplit(": ", 1)
                diet[k] = int(v)
    return lines, total, diet


def grade(case, out):
    """Returns a list of {check, ok, detail}. Each expectation in the case becomes one check."""
    x, checks = case["expect"], []

    def add(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    box = out.get("outbox", [])
    if case["kind"] == "broken":
        add("Rejected, not processed", out.get("ok") is False, f"ok={out.get('ok')}")
        add("Nothing sent to guests", all(m["kind"] == "roster_error" for m in box), f"{len(box)} email(s)")
        errs = " ".join(out.get("errors", []))
        add(f"Error names the problem: “{x['error']}”", x["error"].lower() in errs.lower(), errs[:300])
        if "host_told" in x:
            told = any(m["kind"] == "roster_error" for m in box)
            add("Host told by email" if x["host_told"] else "No host email possible: error returned to uploader",
                told == x["host_told"], f"host email sent={told}")
        if "error_count_min" in x:
            add(f"All problems listed (≥{x['error_count_min']})", len(out.get("errors", [])) >= x["error_count_min"],
                f"{len(out.get('errors', []))} listed")
    else:
        add("Accepted and processed end to end", out.get("ok") is True, "; ".join(out.get("errors", []))[:300])
        lines, total, diet = _final(out)
        add("Exactly one Final headcount email to host", lines is not None)
        if lines is None:
            return checks
        for gid, want in x.get("lines", {}).items():
            add(f"{gid} | {want[0]} | {want[1]}", lines.get(gid) == want, f"got {lines.get(gid)}")
        if "total" in x:
            add(f"Total headcount = {x['total']}", total == x["total"], f"got {total}")
        if "max_total" in x:
            add(f"Total ≤ capacity {x['max_total']}", total <= x["max_total"], f"got {total}")
        if "line_count" in x:
            add(f"{x['line_count']} guest lines", len(lines) == x["line_count"], f"got {len(lines)}")
        add("Total = sum of guest lines", total == sum(v[1] for v in lines.values()))
        if "dietary" in x:
            add(f"Dietary {x['dietary']}", diet == x["dietary"], f"got {diet}")
        esc = sorted(m["subject"].split("ESCALATION [")[1].rstrip("]") for m in box if m["kind"] == "escalation")
        if "escalations" in x:
            add(f"Escalations {x['escalations'] or 'none'}", esc == sorted(x["escalations"]), f"got {esc}")
        if "waitlisted" in x:
            wl = sorted(m["guest_id"] for m in box if m["kind"] == "waitlist")
            add(f"Waitlist emails to {x['waitlisted']}", wl == sorted(x["waitlisted"]), f"got {wl}")
        for kind, key in (("reminder", "reminders"), ("clarify", "clarifications")):
            if key in x:
                n = sum(m["kind"] == kind for m in box)
                add(f"{x[key]} {kind} email(s)", n == x[key], f"got {n}")
        for gid, n in x.get("emails_to_guest", {}).items():
            got = sum(m.get("guest_id") == gid for m in box)
            add(f"{gid} gets only {n} email(s)", got == n, f"got {got}")
        if "warning" in x:
            add(f"Host warned: “{x['warning']}”", any(x["warning"] in w for w in out.get("warnings", [])), "; ".join(out.get("warnings", [])))
    prefix = x.get("subject_prefix")
    if prefix:
        add(f"Subjects start with {prefix}", box and all(m["subject"].startswith(prefix) for m in box))
    elif box:
        tag = box[0]["subject"].split("]")[0] + "]"
        add("Every subject starts with the event ID", all(m["subject"].startswith(tag) for m in box), tag)
    return checks


def run_case(case):
    files = case.get("files")
    data = [(f, (SAMPLES / f).read_bytes()) for f in files] if files else (SAMPLES / case["file"]).read_bytes()
    t = time.time()
    out = app.simulate(data, case["replies"], case.get("host_messages"))
    checks = grade(case, out)
    return {"id": case["id"], "title": case["title"], "kind": case["kind"], "file": case["file"],
            "passed": all(c["ok"] for c in checks), "checks": checks, "ms": round((time.time() - t) * 1000)}


def run_all(use_llm=False):
    was = llm.set_enabled(use_llm)
    try:
        return [run_case(c) for c in cases()]
    finally:
        llm.set_enabled(was)


def run_unit_tests():
    """Runs tests/ in-process; returns per-test results for the rubric page."""
    was = llm.set_enabled(False)
    try:
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT / "tests"))
        res = _Collect()
        suite.run(res)
        return res.rows
    finally:
        llm.set_enabled(was)


class _Collect(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.rows = []

    def addSuccess(self, t):
        self.rows.append({"test": t.id(), "ok": True, "doc": (t.shortDescription() or "")})

    def addFailure(self, t, err):
        self.rows.append({"test": t.id(), "ok": False, "doc": self._exc_info_to_string(err, t)[-400:]})

    addError = addFailure
