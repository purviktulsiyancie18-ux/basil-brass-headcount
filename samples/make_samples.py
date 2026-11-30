"""Build every sample roster plus samples/cases.json (inputs + expected outcome).

  .venv/bin/python samples/make_samples.py
Valid files exercise the full flow; broken ones mimic the mistakes a real host makes in Excel.
tests/test_samples.py runs every case; the website lists them for one-click runs.
"""
import json
import random
import shutil
from pathlib import Path

import openpyxl

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE.parent / "sample.xlsx"
G = ["guest_id", "name", "email", "vip"]
E = ["event_id", "event_name", "venue_capacity", "host_email", "reminder_gap_minutes", "rsvp_window_minutes"]
FIRST = ["Aarav", "Diya", "Kabir", "Ananya", "Rohan", "Isha", "Vikram", "Meera", "Arjun", "Sneha", "Nikhil", "Pooja",
         "Rahul", "Kavya", "Siddharth", "Tara", "Aditya", "Riya", "Karan", "Neha"]
LAST = ["Sharma", "Iyer", "Kulkarni", "Deshpande", "Mehta", "Patil", "Joshi", "Rao", "Gupta", "Nair"]


def book(path, guests, event, gname="Guests", ename="Event", ghdr=G, ehdr=E, skip=()):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    if "guests" not in skip:
        ws = wb.create_sheet(gname)
        ws.append(ghdr)
        for g in guests:
            ws.append(g)
    if "event" not in skip:
        ws = wb.create_sheet(ename)
        ws.append(ehdr)
        for r in event:
            ws.append(r)
    if not wb.worksheets:
        wb.create_sheet("Notes").append(["nothing here"])
    wb.save(HERE / path)


def people(n, vip=(), domain="example.com"):
    out = []
    for i in range(1, n + 1):
        f, l = FIRST[(i - 1) % len(FIRST)], LAST[(i * 7) % len(LAST)]
        out.append([f"G{i:03d}", f"{f} {l}", f"{f.lower()}.{l.lower()}{i}@{domain}", "Yes" if i in vip else "No"])
    return out


def ev(eid="EV-01", name="Annual Client Dinner", cap=60, host="host@example.com", gap=15, win=45):
    return [[eid, name, cap, host, gap, win]]


def r(at, guest, text):
    return {"at": at, "from": guest[2] if isinstance(guest, list) else guest, "text": text}


cases = []


def case(cid, title, file, kind, replies=(), host=(), files=None, **expect):
    """files: the sheets arrive as separate uploads (file is then the first of them)."""
    cases.append({"id": cid, "title": title, "file": file, "kind": kind, "replies": list(replies),
                  "host_messages": list(host), "expect": expect, **({"files": files} if files else {})})


def main():
    for f in HERE.glob("*.xlsx"):
        f.unlink()
    # ---------------- valid ----------------
    shutil.copy(TEMPLATE, HERE / "01_template_exact.xlsx")
    neha = "neha.joshi@example.com"
    case("01a", "Provided template - VIP says yes with wife (vegetarian)", "01_template_exact.xlsx", "valid",
         [r(5, neha, "Yes! Will bring my wife, she is vegetarian")],
         lines={"G001": ["ATTENDING", 2]}, total=2, dietary={"vegetarian": 1}, escalations=[], reminders=0)
    case("01b", "Provided template - VIP never replies", "01_template_exact.xlsx", "valid", [],
         lines={"G001": ["NO_REPLY", 0]}, total=0, escalations=["G001"], reminders=2)
    case("01c", "Provided template - maybe, then clear yes after clarification", "01_template_exact.xlsx", "valid",
         [r(3, neha, "maybe, let me check"), r(20, neha, "Yes, coming alone. I'm Jain.")],
         lines={"G001": ["ATTENDING", 1]}, total=1, dietary={"jain": 1}, clarifications=1, reminders=0)
    case("01d", "Provided template - maybe twice, counted as not attending", "01_template_exact.xlsx", "valid",
         [r(3, neha, "maybe"), r(20, neha, "still not sure, will let you know")],
         lines={"G001": ["DECLINED", 0]}, total=0, clarifications=1, escalations=[])
    case("01e", "Provided template - asks to be left alone", "01_template_exact.xlsx", "valid",
         [r(2, neha, "Please stop emailing me")], lines={"G001": ["DECLINED", 0]}, total=0, emails_to_guest={"G001": 1})

    g = people(12, vip={1, 2})
    book("02_dinner_12_mixed.xlsx", g, ev("EV-02", "Founders' Dinner", cap=14, gap=10, win=40))
    case("02", "12 guests, mixed natural replies", "02_dinner_12_mixed.xlsx", "valid", [
        r(1, g[2], "Yes, coming with my husband and two kids."),     # G003 party 4
        r(2, g[3], "Sorry, can't make it"),                          # G004 declined
        r(3, g[4], "Attending +1. Both vegetarian."),                # G005 party 2
        r(4, g[5], "Count me in, just me. Gluten free please."),     # G006 party 1
        r(6, g[6], "maybe, let me check"),                           # G007 clarify -> silent -> declined
        r(8, g[7], "Yes, family of 4"),                              # G008 party 4 (fits: 4+2+1+4=11)
        r(9, g[8], "Yes +2"),                                        # G009 party 3 -> 14 exactly
        r(12, g[9], "Yes!"),                                         # G010 -> waitlisted
        r(30, g[0], "Yes, with my wife"),                            # G001 VIP late -> seated first, bumps last ones
        r(15, g[10], "unsubscribe"),                                 # G011 declined, no more mail
    ], lines={"G001": ["ATTENDING", 2], "G002": ["NO_REPLY", 0], "G003": ["ATTENDING", 4], "G004": ["DECLINED", 0],
              "G005": ["ATTENDING", 2], "G006": ["ATTENDING", 1], "G007": ["DECLINED", 0], "G008": ["ATTENDING", 4],
              "G009": ["WAITLISTED", 0], "G010": ["ATTENDING", 1], "G011": ["DECLINED", 0], "G012": ["NO_REPLY", 0]},
         total=14, escalations=["G002"], waitlisted=["G009"], dietary={"vegetarian": 2, "gluten-free": 1})

    g = people(8, vip={8})
    book("03_overflow_vip_late.xlsx", g, ev("EV-03", "Board Offsite", cap=6, gap=15, win=60))
    case("03", "Capacity 6: late VIP takes a seat, last two repliers waitlisted", "03_overflow_vip_late.xlsx", "valid",
         [r(1, g[0], "yes with my wife"), r(2, g[1], "yes"), r(3, g[2], "yes +1"), r(4, g[3], "yes"),
          r(5, g[4], "yes"), r(50, g[7], "Yes, I'll be there")],
         lines={"G001": ["ATTENDING", 2], "G002": ["ATTENDING", 1], "G003": ["ATTENDING", 2], "G004": ["WAITLISTED", 0],
                "G005": ["WAITLISTED", 0], "G008": ["ATTENDING", 1]}, total=6, waitlisted=["G004", "G005"])

    rnd = random.Random(11)
    g = people(120, vip=set(range(1, 11)))
    book("04_offsite_120.xlsx", g, ev("EV-04", "Annual Offsite Goa", cap=100, gap=20, win=110))
    texts = ["Yes", "Yes, with my wife", "Sorry, can't make it", "Attending +1, vegetarian", "maybe", "Count me in, Jain",
             "Will not be able to attend", "Yes, family of 3", "Please remove me from this list"]
    replies = [r(rnd.randint(1, 100), x, rnd.choice(texts)) for x in g if rnd.random() < 0.85]
    case("04", "120 guests, capacity 100, random replies (scale)", "04_offsite_120.xlsx", "valid", replies,
         max_total=100, line_count=120)

    book("05_messy_but_valid.xlsx",
         [["G001", "  Neha Joshi ", " NEHA.JOSHI@Example.com ", "yes", "window seat"], [None] * 5,
          ["G002", "", "ravi@example.com", "N", ""], ["G003", "Asha Rao", "asha@example.com", "TRUE", ""], [None] * 5],
         [["EV-05", "Spring Mixer", "60", "Host@Example.com", "15", "45"]],
         gname=" guests ", ename="EVENT", ghdr=["Guest ID", "Name", "E-mail", "VIP", "Notes"],
         ehdr=["EVENT_ID", "Event Name", "Venue Capacity", "Host Email", "Reminder Gap Minutes", "RSVP Window Minutes"])
    case("05", "Header spelled 'E-mail', 'Guest ID', sheet ' guests ': still read", "05_messy_but_valid.xlsx", "valid",
         [r(1, "neha.joshi@example.com", "yes")],
         lines={"G001": ["ATTENDING", 1], "G002": ["NO_REPLY", 0], "G003": ["NO_REPLY", 0]}, escalations=["G003"])
    book("06_messy_valid.xlsx",
         [["G001", "  Neha Joshi ", " NEHA.JOSHI@Example.com ", "yes", "window seat"], [None] * 5,
          ["G002", "", "ravi@example.com", "N", ""], [3, "Asha Rao", "asha@example.com", "TRUE", ""], [None] * 5],
         [["EV-06", "Spring Mixer", "60", "Host@Example.com", "15", "45"]],
         gname=" guests ", ename="EVENT", ghdr=["Guest ID", "Name", "Email", "VIP ", "Notes"],
         ehdr=["EVENT_ID", "Event Name", "Venue Capacity", "Host Email", "Reminder Gap Minutes", "RSVP Window Minutes"])
    case("06", "Messy but valid: case, spaces, blank rows, text numbers, extra column", "06_messy_valid.xlsx", "valid",
         [r(1, "neha.joshi@example.com", "yes"), r(2, "Ravi <RAVI@example.com>", "no")],
         lines={"G001": ["ATTENDING", 1], "G002": ["DECLINED", 0], "3": ["NO_REPLY", 0]}, escalations=["3"],
         warning="missing name")
    book("07_no_reminders.xlsx", people(2), ev("EV-07", cap=10, gap=60, win=45))
    case("07", "Reminder gap longer than window: zero reminders, warning", "07_no_reminders.xlsx", "valid", [],
         reminders=0, warning="no reminders")
    book("08_sheets_renamed.xlsx", people(2), ev("EV-08"), gname="Sheet1", ename="Sheet2")
    case("08", "Sheets named Sheet1/Sheet2 but right columns: found by header", "08_sheets_renamed.xlsx", "valid",
         [r(1, people(2)[0], "yes")], lines={"G001": ["ATTENDING", 1], "G002": ["NO_REPLY", 0]})
    book("09_two_event_rows.xlsx", people(1), ev("EV-09") + ev("EV-99"))
    case("09", "Two event rows: first used, host warned", "09_two_event_rows.xlsx", "valid", [], warning="using the first",
         subject_prefix="[EV-09]")

    # ---------------- broken ----------------
    p = people(3)
    book("10_missing_guests_sheet.xlsx", p, ev("EV-10"), skip=("guests",))
    case("10", "Missing Guests sheet", "10_missing_guests_sheet.xlsx", "broken", error="Missing sheet 'Guests'", host_told=True)
    book("11_missing_event_sheet.xlsx", p, ev(), skip=("event",))
    case("11", "Missing Event sheet", "11_missing_event_sheet.xlsx", "broken", error="Missing sheet 'Event'", host_told=False)
    book("12_empty_guest_list.xlsx", [], ev("EV-12"))
    case("12", "Guest sheet has headers only", "12_empty_guest_list.xlsx", "broken", error="guest list is empty", host_told=True)
    book("13_guest_without_email.xlsx", [p[0], ["G002", "No Mail", "", "No"], p[2]], ev("EV-13"))
    case("13", "A guest with no email", "13_guest_without_email.xlsx", "broken", error="G002): missing email", host_told=True)
    book("14_no_host_email.xlsx", p, ev("EV-14", host=""))
    case("14", "Event with no host email", "14_no_host_email.xlsx", "broken", error="missing host_email", host_told=False)
    book("15_invalid_guest_email.xlsx", [p[0], ["G002", "Typo", "ravi.example.com", "No"]], ev("EV-15"))
    case("15", "Guest email without @", "15_invalid_guest_email.xlsx", "broken", error="not a valid email", host_told=True)
    book("16_duplicate_guest_id.xlsx", [p[0], ["G001", "Twin", "twin@example.com", "No"]], ev("EV-16"))
    case("16", "Duplicate guest_id", "16_duplicate_guest_id.xlsx", "broken", error="duplicate guest_id", host_told=True)
    book("17_duplicate_email.xlsx", [p[0], ["G002", "Same", p[0][2].upper(), "No"]], ev("EV-17"))
    case("17", "Two guests share one email", "17_duplicate_email.xlsx", "broken", error="also used by", host_told=True)
    book("18_capacity_text.xlsx", p, ev("EV-18", cap="sixty"))
    case("18", "Capacity typed as words", "18_capacity_text.xlsx", "broken", error="venue_capacity", host_told=True)
    book("19_capacity_zero.xlsx", p, ev("EV-19", cap=0))
    case("19", "Capacity zero", "19_capacity_zero.xlsx", "broken", error="venue_capacity", host_told=True)
    book("20_negative_window.xlsx", p, ev("EV-20", win=-45))
    case("20", "Negative RSVP window", "20_negative_window.xlsx", "broken", error="rsvp_window_minutes", host_told=True)
    book("21_vip_garbage.xlsx", [p[0], ["G002", "Who", "who@example.com", "sometimes"]], ev("EV-21"))
    case("21", "VIP column says 'sometimes'", "21_vip_garbage.xlsx", "broken", error="vip must be", host_told=True)
    book("22_missing_column.xlsx", [x[:2] + x[3:] for x in p], ev("EV-22"), ghdr=["guest_id", "name", "vip"])
    case("22", "Guests sheet has no email column", "22_missing_column.xlsx", "broken", error="missing column(s): email", host_told=True)
    book("23_event_no_row.xlsx", p, [])
    case("23", "Event sheet has headers but no row", "23_event_no_row.xlsx", "broken", error="no event row", host_told=False)
    (HERE / "24_csv_renamed.xlsx").write_text("guest_id,name,email,vip\nG001,Neha,neha@example.com,Yes\n")
    case("24", "A CSV renamed to .xlsx", "24_csv_renamed.xlsx", "broken", error="Could not read the file", host_told=False)
    (HERE / "25_corrupt.xlsx").write_bytes(TEMPLATE.read_bytes()[:900])
    case("25", "Truncated / corrupt workbook", "25_corrupt.xlsx", "broken", error="Could not read the file", host_told=False)
    (HERE / "26_empty_file.xlsx").write_bytes(b"")
    case("26", "Zero-byte file", "26_empty_file.xlsx", "broken", error="file is empty", host_told=False)
    book("27_missing_event_id.xlsx", p, ev(""))
    case("27", "Event without event_id", "27_missing_event_id.xlsx", "broken", error="missing event_id", host_told=True,
         subject_prefix="[NO-EVENT-ID]")
    book("28_bad_host_email.xlsx", p, ev("EV-28", host="host(at)example.com"))
    case("28", "Host email malformed", "28_bad_host_email.xlsx", "broken", error="host_email", host_told=False)
    book("29_many_errors.xlsx", [["", "No ID", "", "maybe"], ["G002", "Ok", "bad", "No"]], ev("EV-29", cap=-1, gap="x"))
    case("29", "Several problems at once: all listed together", "29_many_errors.xlsx", "broken",
         error="missing guest_id", error_count_min=5, host_told=True)

    # ---------------- sheets split across several files ----------------
    g = people(4)
    book("30a_event_only.xlsx", [], ev("EV-30", cap=10), skip=("guests",))
    book("30b_guests_only.xlsx", g, [], skip=("event",))
    f30 = ["30a_event_only.xlsx", "30b_guests_only.xlsx"]
    case("30", "Event and Guests uploaded as two separate files", f30[0], "valid", [
        r(2, g[0], "Yes, coming with my wife"), r(3, g[1], "Sorry, can't make it"), r(4, g[2], "Yes!")],
        files=f30, lines={"G001": ["ATTENDING", 2], "G002": ["DECLINED", 0], "G003": ["ATTENDING", 1], "G004": ["NO_REPLY", 0]},
        total=3, line_count=4, escalations=[])

    g = people(5, vip={1, 2})
    book("31a_event_and_vips.xlsx", g[:2], ev("EV-31", cap=4))
    book("31b_more_guests.xlsx", g[2:], [], skip=("event",))
    f31 = ["31a_event_and_vips.xlsx", "31b_more_guests.xlsx"]
    case("31", "Guest list split over two files (VIPs + everyone else)", f31[0], "valid", [
        r(2, g[1], "Yes +1"), r(3, g[2], "Yes, just me"), r(5, g[3], "Yes, coming with my husband"), r(6, g[4], "No thanks")],
        files=f31, lines={"G001": ["NO_REPLY", 0], "G002": ["ATTENDING", 2], "G003": ["ATTENDING", 1],
                          "G004": ["WAITLISTED", 0], "G005": ["DECLINED", 0]},
        total=3, line_count=5, escalations=["G001"], waitlisted=["G004"])

    g = people(3)
    book("32a_event_sheet1.xlsx", [], ev("EV-32"), ename="Sheet1", skip=("guests",))
    book("32b_guests_sheet1.xlsx", g, [], gname="Sheet1", skip=("event",))
    f32 = ["32a_event_sheet1.xlsx", "32b_guests_sheet1.xlsx"]
    case("32", "Separate files whose sheets are just called Sheet1", f32[0], "valid",
         [r(1, x, "Yes, I'll be there") for x in g], files=f32, total=3, line_count=3)

    g = people(3)
    book("33a_full_workbook.xlsx", g, ev("EV-33"))
    book("33b_second_event.xlsx", [], ev("EV-33B"), skip=("guests",))
    case("33", "Two files both have an Event sheet", "33a_full_workbook.xlsx", "broken",
         files=["33a_full_workbook.xlsx", "33b_second_event.xlsx"], error="More than one file has an 'Event' sheet", host_told=False)

    g = people(4)
    book("34a_event.xlsx", [], ev("EV-34"), skip=("guests",))
    book("34b_guests_part1.xlsx", g[:3], [], skip=("event",))
    book("34c_guests_part2.xlsx", g[2:], [], skip=("event",))
    case("34", "Same guest appears in two guest files", "34a_event.xlsx", "broken",
         files=["34a_event.xlsx", "34b_guests_part1.xlsx", "34c_guests_part2.xlsx"], error="duplicate guest_id 'G003'", host_told=True)

    g = people(4)
    book("35a_guests_part1.xlsx", g[:2], [], skip=("event",))
    book("35b_guests_part2.xlsx", g[2:], [], skip=("event",))
    case("35", "Two guest files but no Event file", "35a_guests_part1.xlsx", "broken",
         files=["35a_guests_part1.xlsx", "35b_guests_part2.xlsx"], error="none of the uploaded files has one", host_told=False)

    book("36a_event.xlsx", [], ev("EV-36"), skip=("guests",))
    (HERE / "36b_guests_csv_renamed.xlsx").write_text("guest_id,name,email,vip\nG001,Neha,neha@example.com,Yes\n")
    case("36", "One of the files is a CSV renamed to .xlsx", "36a_event.xlsx", "broken",
         files=["36a_event.xlsx", "36b_guests_csv_renamed.xlsx"], error="'36b_guests_csv_renamed.xlsx': could not read it",
         host_told=True)

    (HERE / "cases.json").write_text(json.dumps(cases, indent=1))
    print(f"{len(cases)} cases, {len(list(HERE.glob('*.xlsx')))} files")


if __name__ == "__main__":
    main()
