"""One event's RSVP run. Time is minutes since upload, passed in by the caller, so the same code
runs in real time (server) or instantly (scenario/test runner).

Guest states: pending -> yes | no | maybe -> (clarify sent) -> yes | no | unclear.
Final statuses: ATTENDING, DECLINED, WAITLISTED, NO_REPLY.
"""
import json
import re
from email.utils import parseaddr
from pathlib import Path

import parse

UNCLEAR_STATUS = "DECLINED"  # brief: still unclear after one clarification = "counted as not attending"
MAX_REMINDERS = 2
FEEDBACK = Path(__file__).parent / "feedback" / "corrections.jsonl"
LINE_RE = re.compile(r"^\s*([A-Za-z0-9_\-]+)\s*\|\s*(ATTENDING|DECLINED|WAITLISTED|NO_REPLY)\s*\|\s*(\d+)\s*$", re.I | re.M)


class Event:
    def __init__(self, event, guests, now=0.0):
        self.ev, self.guests = event, guests
        self.tag = f"[{event['event_id']}]"
        self.close_at = float(event["rsvp_window_minutes"])
        gap = float(event["reminder_gap_minutes"])
        self.reminder_times = [gap * k for k in range(1, MAX_REMINDERS + 1) if gap * k < self.close_at]
        self.reminders_done = 0
        self.closed = False
        self.outbox, self.log, self.overrides, self.feedback = [], [], {}, []
        self.final = None
        self.by_email = {g["email"]: g for g in guests}
        self.by_id = {g["guest_id"].upper(): g for g in guests}
        for i, g in enumerate(guests):
            g.update(idx=i, state="pending", plus_ones=0, dietary={}, yes_at=None, replies=[],
                     reminders=0, clarified=False, stopped=False, status=None)
        for g in guests:
            self._send(now, g, "invite", f"{self.tag} You're invited: {event['event_name'] or 'our event'} - please RSVP", self._invite_body(g))

    # ---------- mail ----------
    def _send(self, at, g, kind, subject, body):
        to = g["email"] if isinstance(g, dict) else g
        if isinstance(g, dict) and g["stopped"]:
            self.log.append({"at": at, "skip": kind, "guest_id": g["guest_id"], "why": "guest asked not to be emailed or declined"})
            return
        assert subject.startswith(self.tag)
        self.outbox.append({"at": round(at, 2), "to": to, "subject": subject, "body": body, "kind": kind,
                            "guest_id": g["guest_id"] if isinstance(g, dict) else None})

    def _hi(self, g):
        return f"Hi {g['name'].split()[0]}," if g["name"] else "Hello,"

    def _ask(self):
        return ("Please reply to this email and tell us:\n"
                "1. Will you be attending? (yes / no)\n"
                "2. Will you bring anyone? If so, how many people?\n"
                "3. Any dietary requirements for you or your guests (e.g. vegetarian, Jain, vegan, allergies)?\n")

    def _invite_body(self, g):
        return (f"{self._hi(g)}\n\nYou're invited to {self.ev['event_name'] or 'our event'} ({self.ev['event_id']}).\n\n"
                f"{self._ask()}\nIf you'd rather not receive emails about this event, just say so and we'll stop.\n\n- Basil & Brass Events")

    # ---------- clock ----------
    def advance(self, now, inclusive=True):
        """Fire every reminder/close that is due at `now`."""
        while self.reminders_done < len(self.reminder_times):
            t = self.reminder_times[self.reminders_done]
            if t > now or (not inclusive and t == now):
                break
            self.reminders_done += 1
            for g in self.guests:
                if g["state"] == "pending" and not g["replies"] and g["reminders"] < MAX_REMINDERS:
                    g["reminders"] += 1
                    self._send(t, g, "reminder", f"{self.tag} Reminder {g['reminders']}: please RSVP for {self.ev['event_name'] or 'our event'}",
                               f"{self._hi(g)}\n\nWe haven't heard from you yet.\n\n{self._ask()}\n- Basil & Brass Events")
        if not self.closed and (now > self.close_at or (inclusive and now == self.close_at)):
            self.close(self.close_at)

    # ---------- inbound ----------
    def receive(self, sender, text, at, parsed=None):
        at = max(float(at), 0.0)
        self.advance(at, inclusive=False)  # a reply landing exactly at reminder time beats the reminder
        addr = parseaddr(str(sender or ""))[1].strip().lower() or str(sender or "").strip().lower()
        if addr == self.ev["host_email"]:
            return self._host_message(text, at)
        g = self.by_email.get(addr) or self.by_id.get(str(sender or "").strip().upper())
        if g is None:
            self.log.append({"at": at, "ignored": "unknown sender", "from": addr})
            return {"ok": False, "reason": "unknown sender"}
        if self.closed:
            self.log.append({"at": at, "ignored": "after close", "guest_id": g["guest_id"]})
            return {"ok": False, "reason": "RSVP window closed"}
        p = parsed or parse.parse(text)  # live runs replay stored reads, so a rebuild never re-asks the LLM
        g["replies"].append({"at": at, "text": str(text)[:2000], "parsed": p})
        if p.get("optout"):
            g["stopped"] = True
        intent, prev = p["intent"], g["state"]
        if intent == "yes":
            g["state"], g["plus_ones"] = "yes", p["plus_ones"]
            if p["dietary"]:
                g["dietary"] = p["dietary"]
            if g["yes_at"] is None:
                g["yes_at"] = at  # keeps their place in line if they later change party size
        elif intent == "no":
            g.update(state="no", plus_ones=0, stopped=True)
        elif intent == "none" and prev == "yes":
            if p["dietary"]:  # follow-up like "forgot to say, my wife is vegan"
                g["dietary"] = {**g["dietary"], **p["dietary"]}
        else:  # maybe, or no RSVP signal from someone without a clear answer
            if g["clarified"]:
                g.update(state="unclear", plus_ones=0, stopped=True)
            else:
                g.update(state="maybe", clarified=True, plus_ones=0, yes_at=None)
                self._send(at, g, "clarify", f"{self.tag} Quick check on your RSVP for {self.ev['event_name'] or 'our event'}",
                           f"{self._hi(g)}\n\nThanks for your reply. We want to hold the right number of seats, so could you "
                           f"confirm with a clear yes or no?\n\n{self._ask()}\n"
                           "If we don't get a clear answer before RSVPs close, we'll count you as not attending.\n\n- Basil & Brass Events")
        if g["state"] != "yes":
            g["yes_at"] = None
        self.log.append({"at": at, "guest_id": g["guest_id"], "from_state": prev, "to_state": g["state"],
                         "parsed": {k: p[k] for k in ("intent", "plus_ones", "dietary", "optout", "confidence", "source")}})
        return {"ok": True, "guest_id": g["guest_id"], "state": g["state"], "parsed": p}

    # ---------- host feedback ----------
    def _host_message(self, text, at):
        """Host corrects lines in the same format as the report, e.g. 'G004 | ATTENDING | 1'."""
        found = LINE_RE.findall(str(text or ""))
        bad = [gid for gid, _, _ in found if gid.upper() not in self.by_id]
        rows = [(gid.upper(), st.upper(), int(n)) for gid, st, n in found if gid.upper() in self.by_id]
        rows = [r for r in rows if not (r[1] == "ATTENDING" and r[2] < 1)]
        if not rows:
            self._send(at, self.ev["host_email"], "host_help", f"{self.tag} Could not read your correction",
                       "To correct a guest, reply with lines in the report format, e.g.\nG004 | ATTENDING | 2\n"
                       + (f"Unknown guest IDs: {', '.join(bad)}\n" if bad else ""))
            return {"ok": False, "reason": "no valid correction lines", "unknown_ids": bad}
        trial = {**self.overrides, **{gid: (st, n) for gid, st, n in rows}}
        alloc, seats = self._allocate(trial)
        # after close, a correction may not silently bump someone already counted as attending
        bumped = [g["guest_id"] for g in self.guests if self.closed and g["status"] == "ATTENDING"
                  and g["guest_id"].upper() not in trial and alloc[g["guest_id"]][0] != "ATTENDING"]
        if seats > self.ev["venue_capacity"] or bumped:
            self._send(at, self.ev["host_email"], "host_help", f"{self.tag} Correction not applied: over capacity",
                       f"Those changes need more than the {self.ev['venue_capacity']} seats the venue holds"
                       + (f" and would remove {', '.join(bumped)} from the headcount" if bumped else "")
                       + ". Nothing was changed. To make room, also mark someone DECLINED in the same reply.")
            return {"ok": False, "reason": "over capacity", "seats": seats, "would_bump": bumped}
        before = {g["guest_id"]: g["status"] for g in self.guests}
        self.overrides = trial
        items = [{"event_id": self.ev["event_id"], "guest_id": gid, "host_status": st, "host_count": n,
                  "system_status": self.by_id[gid]["status"], "replies": [r["text"] for r in self.by_id[gid]["replies"]]}
                 for gid, st, n in rows]
        self.feedback += items  # every human correction becomes a labelled eval case
        try:
            FEEDBACK.parent.mkdir(exist_ok=True)
            with open(FEEDBACK, "a") as f:
                f.writelines(json.dumps(i) + "\n" for i in items)
        except OSError:
            pass  # read-only disk (serverless): the items still go back in the response
        if self.closed:
            self._report(at, revised=True)
            for g in self.guests:  # keep the waitlist promise: tell people a seat opened
                if before[g["guest_id"]] == "WAITLISTED" and g["status"] == "ATTENDING":
                    self._send(at, g, "seat_opened", f"{self.tag} A seat has opened up - you're confirmed",
                               f"{self._hi(g)}\n\nGood news: a seat has opened up and you are now confirmed for "
                               f"{self.ev['event_name'] or 'our event'}.\n\n- Basil & Brass Events")
        return {"ok": True, "applied": rows}

    # ---------- close ----------
    def _allocate(self, overrides):
        """Returns ({guest_id: (status, seats)}, seats_used). VIPs first, then reply order; parties are never split."""
        out = {}
        for g in self.guests:
            if g["state"] in ("no", "unclear"):
                out[g["guest_id"]] = ("DECLINED" if g["state"] == "no" else UNCLEAR_STATUS, 0)
            elif g["state"] in ("pending", "maybe"):
                out[g["guest_id"]] = ("NO_REPLY", 0) if not g["replies"] else (UNCLEAR_STATUS, 0)
        forced = {gid.upper(): v for gid, v in overrides.items()}
        cand = sorted((g for g in self.guests if g["state"] == "yes" and g["guest_id"].upper() not in forced),
                      key=lambda g: (not g["vip"], g["yes_at"], g["idx"]))
        used = sum(n for st, n in forced.values() if st == "ATTENDING")
        cap = self.ev["venue_capacity"]
        for g in cand:
            party = 1 + g["plus_ones"]
            if used + party <= cap:
                out[g["guest_id"]], used = ("ATTENDING", party), used + party
            else:
                out[g["guest_id"]] = ("WAITLISTED", 0)
        for gid, (st, n) in forced.items():
            out[self.by_id[gid]["guest_id"]] = (st, n if st == "ATTENDING" else 0)
        return out, used

    def close(self, at):
        if self.closed:
            return
        self.closed = True
        alloc, _ = self._allocate(self.overrides)
        for g in self.guests:
            g["status"] = alloc[g["guest_id"]][0]
        for g in self.guests:  # escalate first: the host should hear "straight away"
            if g["vip"] and g["status"] == "NO_REPLY" and g["guest_id"].upper() not in self.overrides:
                self._send(at, self.ev["host_email"], "escalation", f"{self.tag} ESCALATION [{g['guest_id']}]",
                           f"VIP guest {g['guest_id']} ({g['name'] or 'no name'}, {g['email']}) has not replied and RSVPs are now closed.\n"
                           f"They are NOT counted in the final headcount. This is your call.\n"
                           f"To seat them, reply with: {g['guest_id']} | ATTENDING | <people incl. guests>")
        for g in self.guests:
            if g["status"] == "WAITLISTED":
                self._send(at, g, "waitlist", f"{self.tag} You're on the waitlist for {self.ev['event_name'] or 'our event'}",
                           f"{self._hi(g)}\n\nThank you for confirming. The venue is now full, so you are on the WAITLIST and "
                           "do not have a confirmed seat yet. We'll email you if a seat opens up.\n\n- Basil & Brass Events")
        self._report(at)

    def _report(self, at, revised=False):
        alloc, used = self._allocate(self.overrides)
        lines, diet, notes = [], {}, []
        for g in self.guests:
            st, n = alloc[g["guest_id"]]
            g["status"] = st
            lines.append(f"{g['guest_id']} | {st} | {n}")
            if st == "ATTENDING":
                for k, v in g["dietary"].items():
                    diet[k] = diet.get(k, 0) + min(v, n)
            if g["guest_id"].upper() in self.overrides:
                notes.append(f"- {g['guest_id']}: set by host.")
            elif g["vip"] and st == "NO_REPLY":
                notes.append(f"- {g['guest_id']}: VIP, no reply, not counted (see ESCALATION email).")
            elif g["state"] == "unclear" or (g["state"] == "maybe" and st != "NO_REPLY"):
                last = g["replies"][-1]["text"].replace("|", "/").replace("\n", " ")[:120]
                notes.append(f"- {g['guest_id']}: reply still unclear after clarification, counted as not attending. Last reply: \"{last}\"")
            elif st == "WAITLISTED":
                notes.append(f"- {g['guest_id']}: waitlisted (party of {1 + g['plus_ones']}{', VIP' if g['vip'] else ''}).")
            elif st == "ATTENDING" and g["replies"] and g["replies"][-1]["parsed"].get("confidence", 1) < 0.75:
                notes.append(f"- {g['guest_id']}: low-confidence read of reply, please glance at it.")
        body = "\n".join(lines) + f"\n\nTotal headcount: {used}\n"
        body += "Dietary requirements:\n" + ("".join(f"{k}: {v}\n" for k, v in sorted(diet.items())) or "none\n")
        body += f"\nVenue capacity: {self.ev['venue_capacity']} (seats used {used})\n"
        if notes:
            body += "\nNotes for the host:\n" + "\n".join(notes) + "\n"
        body += "\nTo correct a guest, reply with a corrected line in the same format as the guest lines above.\n"
        assert used <= self.ev["venue_capacity"]
        self.final = {"lines": lines, "total": used, "dietary": diet}
        self._send(at, self.ev["host_email"], "final", f"{self.tag} Final headcount" + (" (revised)" if revised else ""), body)
