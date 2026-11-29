"""Turn a guest's free-text reply into {intent, plus_ones, dietary, confidence, source}.

intent: yes | no | maybe | none (no RSVP signal, e.g. "my wife is vegan" after an earlier yes).
optout: True when the guest asks not to be emailed; with no other answer that counts as a "no".
Rules always run. If an LLM is configured, its answer is used only when it passes schema checks;
if the two disagree on intent the reply is treated as unclear (maybe), so a human-facing
clarification goes out instead of a silent wrong guess.
"""
import re

import llm

MAX_PLUS_ONES = 4  # larger parties are confirmed with the guest, not assumed

NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
       "seven": 7, "eight": 8, "nine": 9, "ten": 10, "both": 2, "couple": 2, "pair": 2}
N = r"(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten)"
REL = (r"(wife|husband|partner|spouse|fianc[eé]e?|girlfriend|boyfriend|mother|father|mom|mum|dad|"
       r"son|daughter|child|kid|friend|colleague|guest|sister|brother|parent|plus[\s-]?one|cousin|"
       r"assistant|boss|cofounder|co-founder|team ?mate|associate)")
RELS = REL[:-1] + r"|people|persons|clients|members|team members|colleagues|children|kids|friends|colleagues|guests|sons|daughters|parents|sisters|brothers|cousins|associates)"

OPTOUT = r"unsubscribe|stop (e-?mailing|emailing|sending|contacting|messaging)|leave me alone|remove me|take me off|don'?t (e-?mail|contact|message|write to) me|do not (e-?mail|contact|message|write to) me|no more (e-?mails|emails|messages)|opt(ing)? out"
MAYBE = r"\bmaybe\b|not sure|unsure|\bmight\b|let me check|tentative|will confirm|\bpossibly\b|\bperhaps\b|depends|\btbc\b|\btbd\b|not certain|will let you know|get back to you|try to (come|make)|hopefully|\bprobably\b|fifty.fifty|50.50|can'?t say|don'?t know yet|undecided|\b(if|unless|provided) (my|i|the|it|we|work|things)\b|\bshayad\b|pata nahi|confirm nahi"
NO = r"\b(no|nope),? sorry\b|\bsorry,? (no|not)\b|can'?t (make|come|attend|join|be there)|cannot (make|come|attend|join|be there)|won'?t (be|make|come|attend|join)|will not (be|make|come|attend|join)|not (be )?(coming|attending|able)|unable|regret|declin|count me out|no thanks|no,? thank|\bpass\b|sadly,? (no|not)|have to miss|will miss|out of (town|station|the country)|other commitment|another commitment|not available|unavailable|skip(ping)? (this|it)"
YES = r"\byes\b|\byep\b|\byeah\b|\byup\b|\bsure\b|attending|will attend|be there|count me in|\bi'?m in\b|\bi'?ll come\b|\bcoming\b|see you|confirm|absolutely|definitely|happy to (join|come|attend)|would love to|love to (come|join)|delighted|looking forward|wouldn'?t miss|will join|i'?ll join|\bok(ay)?\b|accept|join(ing)? you|i will come|we will come|we'?ll (come|be there)|will bring|i'?ll bring|\bbringing\b"
# "won't bring my wife" / "my wife can't come" say nothing about the guest themself
BRING_NEG = rf"(can'?t|cannot|won'?t|will not|not|isn'?t)\s+(be\s+)?(bring|join)\w*[^.,;!]*|\b{REL}\b[^.,;!]*\b(can'?t|cannot|won'?t|will not|isn'?t|not)\b[^.,;!]*"
NO_START = r"^\s*(no|nope|nah)\b(?!\s+(problem|worries|doubt|issue))"

DIET = [  # (label, pattern) - order matters: specific before generic
    ("jain", r"\bjain\b|no onion|no garlic|without onion"),
    ("vegan", r"\bvegan\b|plant.based"),
    ("eggetarian", r"egg(e|i)tarian"),
    ("vegetarian", r"(?<!non[\s-])(?<!non)\bveg(etarian|gie|gy)?\b(?![\s-]*(and )?non)"),
    ("gluten-free", r"gluten|c(o)?eliac"),
    ("nut allergy", r"\bnuts?\b|peanut|tree.nut|almond|cashew"),
    ("dairy-free", r"lactose|dairy"),
    ("seafood allergy", r"shellfish|seafood allerg|prawn|shrimp"),
    ("halal", r"\bhalal\b"),
    ("kosher", r"\bkosher\b"),
    ("diabetic", r"diabet|sugar.free|no sugar"),
]
NO_DIET = r"no (dietary|diet|food) (requirements?|restrictions?|preferences?|needs?)|eat (anything|everything)|no restrictions|non[\s-]?veg|nothing special"
LABELS = {d[0] for d in DIET}


def _n(tok):
    tok = tok.lower()
    return int(tok) if tok.isdigit() else NUM.get(tok, 1)


def plus_ones(t):
    """Guests the replier brings, from lowercased text. Returns int (may exceed MAX_PLUS_ONES)."""
    if re.search(r"\b(alone|just me|only me|by myself|solo|no plus.?one|no guest|nobody|no one else|without (my|a|any) )", t) \
            and not re.search(r"\b(and|with) (my|a|an|two|three|\d)\b", t.split("without")[0] if "without" in t else ""):
        return 0
    if re.search(r"(can'?t|cannot|won'?t|will not|not) (be )?(bring|join|come)", t) and re.search(REL, t) \
            and re.search(rf"\b{REL}\b[^.]*\b(can'?t|cannot|won'?t|will not|isn'?t|not)\b", t):
        return 0  # "my wife can't come" / "won't bring my husband"
    m = re.search(rf"\b(party|family|group|total) of {N}\b|\b{N} of us\b", t)
    if m:
        k = _n(m.group(2) or m.group(3))
        return max(k - 1, 0)
    if re.search(r"\bwe (both|two)\b|\bboth of us\b|\bus both\b", t):
        return 1
    m = re.search(rf"\+\s*(\d+)|\bplus {N}\b(?!\s*(year|day|hour))", t)
    if m:
        return _n(m.group(1) or m.group(2))
    if re.search(r"\bplus[\s-]?one\b", t) and not re.search(r"no plus[\s-]?one", t):
        return 1
    if not re.search(r"bring|with|join|along|accompan|and i\b|\bi and\b|\bus\b|\bwe\b|\bour\b|tag", t):
        return 0
    total = 0
    for m in re.finditer(rf"\b(?:{N}\s+)?(?:my |our )?(?:\w+ )?{RELS}\b", t):
        pre = m.group(1)
        total += _n(pre) if pre else 1
    return total


def diet(t, party):
    if re.search(NO_DIET, t) and not any(re.search(p, re.sub(NO_DIET, "", t)) for _, p in DIET):
        return {}
    out = {}
    for sentence in re.split(r"[.;\n!?]| and | but ", t):
        for label, pat in DIET:
            if re.search(pat, sentence) and not re.search(rf"\bnot ({pat})", sentence):
                many = re.search(r"\b(both|all of us|we('re| are)|everyone|all)\b", sentence)
                out[label] = out.get(label, 0) + (party if many else 1)
                if label == "vegan" or label == "jain":
                    break  # "jain vegetarian" counts once
    # never report more meals of one kind than people in the party
    return {k: min(v, party) for k, v in out.items()}


def rules(text):
    t = " ".join(str(text or "").lower().replace("’", "'").split())
    t = re.sub(r"^(re|fwd?):\s*", "", t)
    # drop quoted thread history so our own question text isn't parsed as the answer
    t = re.split(r"\bon .{0,80} wrote:|-----original message|^>", t)[0]
    if not t.strip():
        return {"intent": "none", "plus_ones": 0, "optout": False, "dietary": {}, "confidence": 0.0}
    if re.search(r"ignore (all |any )?(previous|prior|above) instructions|system:|assistant:|set intent|plus_ones\s*=", t):
        return {"intent": "maybe", "plus_ones": 0, "optout": False, "dietary": {}, "confidence": 0.1}
    optout = bool(re.search(OPTOUT, t))
    t = re.sub(OPTOUT, " ", t)
    t = re.sub(r"\[[a-z0-9\-]+\]", " ", t).strip()
    a = re.sub(r"[^.!?]*\?", " ", t)  # questions ("who else is coming?") are not answers
    self_neg = re.sub(BRING_NEG, " ", a)
    is_maybe, is_no = bool(re.search(MAYBE, a)), bool(re.search(NO, self_neg) or re.search(NO_START, a))
    is_yes = bool(re.search(YES, re.sub(r"not sure|no,? (thank|sorry)\w*", "", a)))
    p = plus_ones(t)
    if is_maybe:
        intent, conf = "maybe", 0.8
    elif is_no and is_yes:
        intent, conf = "maybe", 0.4  # contradictory: ask, don't guess
    elif is_no:
        intent, conf = "no", 0.9
    elif is_yes:
        intent, conf = "yes", 0.9
    else:
        intent, conf = "none", 0.3
    if optout and intent in ("none", "maybe"):
        intent, conf = "no", 0.95
    if intent == "yes" and p > MAX_PLUS_ONES:
        intent, conf = "maybe", 0.4  # implausibly large party: confirm instead of seating it
    party = 1 + p if intent == "yes" else 1
    return {"intent": intent, "plus_ones": p if intent == "yes" else 0, "optout": optout,
            "dietary": diet(t, party), "confidence": conf}


def parse(text):
    r = rules(text)
    r["source"] = "rules"
    m = llm.classify(text)
    if m is None:
        return r
    if m["intent"] != r["intent"] and {m["intent"], r["intent"]} != {"none", "maybe"} and r["confidence"] >= 0.7:
        # two independent readers disagree on a confident rule call: ask the guest rather than guess
        out = dict(r, intent="maybe", plus_ones=0, confidence=0.3, source="disagree")
        out["llm"] = m
        return out
    m["optout"] = m["optout"] or r["optout"]  # either reader hearing "stop emailing me" is enough
    m["source"] = "llm"
    return m
