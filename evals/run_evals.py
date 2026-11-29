"""Reply-reader eval. Gates: intent >= 95%, plus-ones >= 90%, dietary >= 90%, opt-out 100%, and zero
false "yes" (a wrong yes is the expensive error: a plate the caterer cooks for nobody).

  python evals/run_evals.py [evals/heldout_cases.json]   # default set: parser_cases.json
Uses Gemini when GEMINI_API_KEY is set, else rules. Host corrections waiting in feedback/ are counted.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import parse  # noqa: E402

GATES = {"intent": 0.95, "plus_ones": 0.90, "dietary": 0.90, "optout": 1.0}
SETS = {"tuning": ROOT / "evals" / "parser_cases.json", "heldout": ROOT / "evals" / "heldout_cases.json"}


def evaluate(path, use_llm=None):
    """Returns {cases, reader, metrics{field: {hits, n, acc, gate, ok}}, false_yes, passed, failures[]}."""
    was = parse.llm.set_enabled(use_llm) if use_llm is not None else "keep"
    try:
        cases = json.loads(Path(path).read_text())
        parse.llm.prefetch(c["text"] for c in cases)
        hits = {k: [0, 0] for k in GATES}
        false_yes, fails = 0, []
        for c in cases:
            got = parse.parse(c["text"])
            checks = {"intent": (got["intent"], c["intent"]), "optout": (got["optout"], c.get("optout", False))}
            if "plus_ones" in c:
                checks["plus_ones"] = (got["plus_ones"], c["plus_ones"])
            if "dietary" in c:
                checks["dietary"] = (got["dietary"], c["dietary"])
            for k, (g, want) in checks.items():
                hits[k][1] += 1
                hits[k][0] += g == want
                if g != want:
                    fails.append({"field": k, "got": g, "want": want, "text": c["text"], "source": got["source"]})
            false_yes += got["intent"] == "yes" and c["intent"] != "yes"
        metrics = {k: {"hits": h, "n": n, "acc": h / n if n else 1.0, "gate": GATES[k], "ok": (h / n if n else 1.0) >= GATES[k]}
                   for k, (h, n) in hits.items()}
        return {"cases": len(cases), "reader": "gemini" if parse.llm.available() else "rules", "metrics": metrics,
                "false_yes": false_yes, "passed": false_yes == 0 and all(m["ok"] for m in metrics.values()),
                "failures": fails}
    finally:
        if was != "keep":
            parse.llm.set_enabled(was)


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else SETS["tuning"]
    r = evaluate(path)
    print(f"{r['cases']} cases, reader: {r['reader']}")
    for k, m in r["metrics"].items():
        print(f"  {k:9} {m['hits']}/{m['n']} = {m['acc']:.0%}  (gate {m['gate']:.0%})")
    print(f"  false yes {r['false_yes']}  (gate 0)")
    for f in r["failures"]:
        print(f"  FAIL {f['field']:9} got {f['got']!r} want {f['want']!r} <- {f['text'][:70]!r}")
    fb = ROOT / "feedback" / "corrections.jsonl"
    if fb.exists():
        print(f"{sum(1 for _ in fb.open())} host correction(s) waiting in {fb.relative_to(ROOT)}: promote into parser_cases.json")
    print("PASS" if r["passed"] else "FAIL")
    return 0 if r["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
