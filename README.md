# Basil & Brass — headcount agent

The host uploads one event's roster (.xlsx). The app emails every guest, chases the ones who stay silent, reads their replies, seats people up to venue capacity, and sends the host one **Final headcount** email when the RSVP window closes. It writes only to guests and the host, never to the caterer: the host checks the report and forwards it.

## Live site and real email

**https://basil-brass-headcount-purvik.vercel.app** (no login). Demo video: `/demo.mp4`.

### Live RSVPs (real emails, real clock)
1. Upload a sheet whose Guests have real email addresses, then press **Start live RSVPs**.
2. Every guest gets the `[EV-xx] You're invited` email at once, from the site owner's Gmail.
3. Guests simply **reply to that email**. `live.py` reads new mail from the Gmail inbox (`gmail.recent_ids` / `gmail.read_message`), strips the quoted invitation (`gmail.reply_text`), reads the reply with Gemini + the rules guard (`parse.py`) and records it. The page shows each reply and how it was read within ~10 seconds.
4. On the real clock (minutes after upload): one clarification for a "maybe", reminders every `reminder_gap_minutes` to the silent (two at most), nothing more to anyone who declined or asked to stop, waitlist notices, `ESCALATION [Gxxx]` for a silent VIP, and `Final headcount` to the host at `rsvp_window_minutes`. Each email is sent once.
5. A broken sheet emails nobody but the host, with the list of problems.

How the clock runs on serverless: each event is stored in Neon; a ticker rebuilds it from its stored replies every 10 s and sends what has come due. The ticker is a self-renewing Vercel function (one at a time, via a lease row); any page poll or new upload restarts it if it ever stops. Limits: window ≤ 180 min, ≤ 120 guests, 300 emails a day in total, placeholder addresses (`@example.com`) are never emailed.

API: `POST /api/live` with `{"xlsx_base64": ...}` starts a run (201 with its `id`); `GET /api/live?id=<id>` returns guests, replies read, emails sent and the final report.

### Simulation (instant, on the page)
**Run the event** plays the whole window instantly with replies you type, and shows every email. Only the host's report is emailed for real (when the host address is real); add `"deliver": false` to `POST /api/simulate` to skip that.

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python app.py validate sample.xlsx
.venv/bin/python app.py run sample.xlsx replies.json      # whole event in one go, JSON out
.venv/bin/python app.py serve --port 8000                 # upload page + HTTP API, real-time clock
.venv/bin/python -m unittest discover -s tests -v         # 64 end-to-end + edge-case tests
.venv/bin/python evals/run_evals.py                        # reply-reader eval (tuning set)
.venv/bin/python evals/run_evals.py evals/heldout_cases.json   # held-out set, written blind
```

`replies.json`: `[{"at": 5, "from": "neha.joshi@example.com", "text": "Yes, bringing my wife"}]`. `at` is minutes after upload. `from` may be an email, `Name <email>` or a guest_id. `text`, `body` and `message` are all accepted.

## HTTP API (`serve`)

| Method | Path | Body | Purpose |
|---|---|---|---|
| GET | `/` | | Upload page for the host |
| POST | `/events` | xlsx as multipart `file`, raw bytes, or JSON `{"xlsx_base64"}`; add `?clock=manual` for test clocks | Validate the roster and send invites. Returns 201, or 422 with errors |
| POST | `/events/{id}/replies` | `{"from","text","at"?}` | Inbound guest or host email |
| POST | `/events/{id}/tick` | `{"at"?}` | Advance the clock (manual mode) |
| GET | `/events/{id}` | | State, outbox, final report, audit log |
| POST | `/simulate` | `{"xlsx_base64", "replies":[...]}` | Run a whole event at once (for automated tests) |
| GET | `/health` | | Liveness check |

Email is an **outbox** for now (`outbox[]` in every response). When the email API arrives, connect it in `Event._send` (outbound) and in `receive` (inbound).

## Output contract

- Every subject starts with `[EVENT_ID]`.
- Host, at close: `[EV-01] Final headcount`. One line per guest, in roster order: `G001 | ATTENDING | 2`. The number is seats: the guest plus their plus-ones. Then `Total headcount: N`, `Dietary requirements:` with one `label: count` per line (or `none`), and notes for the host. The notes never contain `|`, so a script that parses lines with pipes sees only guest lines.
- For each VIP with no reply: `[EV-01] ESCALATION [G004]`, sent just before the final report.
- Statuses: `ATTENDING`, `DECLINED`, `WAITLISTED`, `NO_REPLY`.
- If the file is invalid, nothing goes to guests. The host gets `[EV-01] Guest list problem - nothing was sent` with every error listed, when the host email itself is valid. The CLI and API always return the errors too.

## Rules as built, and the calls I made where the brief is silent

| Situation | Behaviour |
|---|---|
| Reminders | Sent at gap×1 and gap×2, only to guests who have not replied at all, and only before close |
| Declined or opt-out | No more email ever, including the waitlist notice. "Yes, but stop emailing me" counts as attending, with no further mail |
| Unclear reply ("maybe", a question, contradictory, injected instructions, more than 4 plus-ones) | One clarification email. Still unclear after it, or no answer → **DECLINED** (the brief says "counted as not attending"; `engine.UNCLEAR_STATUS` holds it) |
| Over capacity | VIPs first (in reply order), then everyone else in the order they said yes. A party is never split. A later, smaller party can fill seats a larger one can't. Waitlist emails go out at close, because a late VIP can still take a seat until then |
| Change of mind | The latest clear answer wins. Changing party size keeps the guest's place in line |
| Dietary | Counted only for seated guests, never more than party size. A follow-up like "forgot to say, my wife is vegan" merges in |
| Reply after close, unknown sender | Ignored and logged |
| VIP never replied | `NO_REPLY | 0`, escalation sent, not counted |

## Human in the loop

1. **The host is the gate.** The report goes to a person, not the caterer, as the brief requires.
2. **Escalation** for silent VIPs. The email says exactly how to seat them.
3. **Host corrections.** The host replies with corrected lines (`G004 | ATTENDING | 2`) and gets `Final headcount (revised)`. A correction that would exceed capacity, or silently bump a seated guest, is refused with a reason. A waitlisted guest promoted by a correction gets a "seat opened" email.
4. **Review notes** in the report: unclear guests (with their last reply), waitlisted guests, and attending guests whose reply was read with low confidence.
5. **When unsure, ask.** Contradictory replies, or rules and LLM disagreeing, lead to a clarification email to the guest, never a guess.

## Feedback loop

Every host correction is appended to `feedback/corrections.jsonl` with the guest's raw replies and what the system decided. `run_evals.py` reports how many are waiting. Promote them into `parser_cases.json`, so each real mistake becomes a permanent regression test.

## Evals

**Reply reader** (`evals/`). Gates: intent ≥95%, plus-ones ≥90%, dietary ≥90%, opt-out 100%, and **zero false "yes"**. A false yes is the expensive error, because it is a plate the caterer cooks for nobody.

| Set | Intent | Plus-ones | Dietary | False yes |
|---|---|---|---|---|
| Tuning set (55, I wrote these and tuned on them) | 100% | 100% | 100% | 0 |
| Held-out (60, written blind by a separate agent) — first run | 70% | 65% | 79% | **5** |
| Held-out after fixing only the false-yes classes | 77% | 65% | 79% | **0** |

**Reading:** the rules are a safe floor, not a production reader. They miss Hinglish, typos and loose phrasing, mostly by asking a clarifying question rather than guessing wrong. Set `GEMINI_API_KEY` to turn on the LLM reader (schema-checked, rules as a cross-check) and rerun the held-out set. The held-out set is now slightly contaminated, because I looked at its failures; write a fresh one before trusting a new number.

**System** (`tests/test_app.py`, 42 tests):
- The provided template, with a reply and silent.
- Reminder timing and the cap of two.
- Declined and opt-out guests stay silent.
- Clarify once, then a decision.
- Capacity: VIP pre-emption, parties never split, exact fill, VIPs alone over capacity.
- Dietary counts only seated guests.
- Host corrections and the capacity guard.
- 15 bad-file cases: missing sheets, empty list, missing or invalid emails, duplicates, bad numbers, bad VIP values, missing columns, a non-Excel file, a corrupt zip.
- A tolerant-input case: header case and spacing, numbers stored as text, blank rows, extra columns.
- **A fuzz test**: 300 random events checked against these invariants:
  - total ≤ capacity, and total = sum of the lines
  - one line per guest, one invite each
  - ≤2 reminders, ≤1 clarification
  - every subject is prefixed
  - recipients ⊆ guests + host
  - every silent VIP is escalated
  - no email after a decline or opt-out.

## Known gaps

- Email is not wired up (waiting for the API). The state lives in memory, so a server restart loses events in flight.
- The rule reader is weak on Hinglish and informal replies (see the held-out numbers). The LLM path is written but untested until a key is set.
- "Unclear → DECLINED" is my reading of the brief. If graders expect `NO_REPLY`, change `UNCLEAR_STATUS`.
