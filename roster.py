"""Load and validate one event's roster workbook. Never raises on bad input: returns errors."""
import io
import re
import zipfile

import openpyxl

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
GUEST_COLS = ["guest_id", "name", "email", "vip"]
EVENT_COLS = ["event_id", "event_name", "venue_capacity", "host_email",
              "reminder_gap_minutes", "rsvp_window_minutes"]
VIP_YES = {"yes", "y", "true", "1", "vip"}
VIP_NO = {"no", "n", "false", "0", ""}


def _key(h):
    """'Guest ID', 'guest_id', 'E-mail ' all compare equal to their template column."""
    return re.sub(r"[^a-z0-9]", "", str(h or "").lower())


def _clean(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _num(v):
    try:
        f = float(_clean(v))
    except ValueError:
        return None
    return f


def _find_sheet(wb, name, cols):
    """Match by sheet name (any case/spacing), else by a header row containing the required columns."""
    for ws in wb.worksheets:
        if _key(ws.title) == name:
            return ws
    for ws in wb.worksheets:
        hdr = [_key(c) for c in next(ws.iter_rows(max_row=1, values_only=True), ())]
        if all(_key(c) in hdr for c in cols[:3]):
            return ws
    return None


def _rows(ws, cols, label, errors):
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        errors.append(f"Sheet '{label}' is empty (no header row).")
        return []
    hdr = [_key(h) for h in rows[0]]
    missing = [c for c in cols if _key(c) not in hdr]
    if missing:
        errors.append(f"Sheet '{label}' is missing column(s): {', '.join(missing)}.")
        return []
    idx = {c: hdr.index(_key(c)) for c in cols}
    out = []
    for n, r in enumerate(rows[1:], start=2):
        rec = {c: (r[i] if i < len(r) else None) for c, i in idx.items()}
        if all(_clean(v) == "" for v in rec.values()):
            continue  # skip blank / formatting-only rows
        rec["_row"] = n
        out.append(rec)
    return out


def load(data):
    """data: bytes of an .xlsx. Returns (event, guests, errors, warnings)."""
    errors, warnings = [], []
    if not data:
        return None, [], ["The uploaded file is empty."], warnings
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError, TypeError) as e:
        return None, [], [f"Could not read the file as an Excel workbook (.xlsx): {type(e).__name__}."], warnings
    except Exception as e:  # openpyxl raises assorted types on junk input
        return None, [], [f"Could not read the file as an Excel workbook (.xlsx): {type(e).__name__}."], warnings

    gws, ews = _find_sheet(wb, "guests", GUEST_COLS), _find_sheet(wb, "event", EVENT_COLS)
    if gws is None:
        errors.append("Missing sheet 'Guests'.")
    if ews is None:
        errors.append("Missing sheet 'Event'.")
    if gws is not None and gws is ews:
        errors.append("Could not tell the 'Guests' and 'Event' sheets apart.")
        return None, [], errors, warnings

    event = None
    if ews is not None:
        n = len(errors)
        erows = _rows(ews, EVENT_COLS, ews.title, errors)
        if not erows and len(errors) == n:
            errors.append("Sheet 'Event' has no event row.")
        if len(erows) > 1:
            warnings.append(f"Sheet 'Event' has {len(erows)} rows; using the first one only.")
        if erows:
            r = erows[0]
            event = {
                "event_id": _clean(r["event_id"]),
                "event_name": _clean(r["event_name"]),
                "host_email": _clean(r["host_email"]).lower(),
                "venue_capacity": _num(r["venue_capacity"]),
                "reminder_gap_minutes": _num(r["reminder_gap_minutes"]),
                "rsvp_window_minutes": _num(r["rsvp_window_minutes"]),
            }
            if not event["event_id"]:
                errors.append("Event is missing event_id.")
            if not event["event_name"]:
                warnings.append("Event is missing event_name.")
            if not event["host_email"]:
                errors.append("Event is missing host_email.")
            elif not EMAIL_RE.match(event["host_email"]):
                errors.append(f"Event host_email '{event['host_email']}' is not a valid email address.")
            cap = event["venue_capacity"]
            if cap is None or cap < 1 or not float(cap).is_integer():
                errors.append(f"venue_capacity must be a whole number of at least 1 (got '{_clean(r['venue_capacity'])}').")
            else:
                event["venue_capacity"] = int(cap)
            for k in ("reminder_gap_minutes", "rsvp_window_minutes"):
                if event[k] is None or event[k] <= 0:
                    errors.append(f"{k} must be a number greater than 0 (got '{_clean(r[k])}').")
            gap, win = event["reminder_gap_minutes"], event["rsvp_window_minutes"]
            if gap and win and gap > 0 and win > 0:
                if gap >= win:
                    warnings.append("reminder_gap_minutes is not shorter than rsvp_window_minutes, so no reminders will go out.")
                if win > 120:
                    warnings.append(f"rsvp_window_minutes is {win:g}; the owner expects the final headcount within 120 minutes.")

    guests = []
    if gws is not None:
        n = len(errors)
        grows = _rows(gws, GUEST_COLS, gws.title, errors)
        if not grows and len(errors) == n:
            errors.append("The guest list is empty.")
        seen_ids, seen_emails = {}, {}
        for r in grows:
            row = r["_row"]
            gid, email = _clean(r["guest_id"]), _clean(r["email"]).lower()
            vip_raw = _clean(r["vip"]).lower()
            if not gid:
                errors.append(f"Guests row {row}: missing guest_id.")
            elif gid in seen_ids:
                errors.append(f"Guests row {row}: duplicate guest_id '{gid}' (also on row {seen_ids[gid]}).")
            else:
                seen_ids[gid] = row
            if not email:
                errors.append(f"Guests row {row} ({gid or 'no id'}): missing email.")
            elif not EMAIL_RE.match(email):
                errors.append(f"Guests row {row} ({gid or 'no id'}): '{email}' is not a valid email address.")
            elif email in seen_emails:
                errors.append(f"Guests row {row} ({gid or 'no id'}): email '{email}' is also used by {seen_emails[email]}; replies could not be told apart.")
            else:
                seen_emails[email] = gid or f"row {row}"
            if vip_raw in VIP_YES:
                vip = True
            elif vip_raw in VIP_NO:
                vip = False
            else:
                vip = False
                errors.append(f"Guests row {row} ({gid or 'no id'}): vip must be Yes or No (got '{_clean(r['vip'])}').")
            if not _clean(r["name"]):
                warnings.append(f"Guests row {row} ({gid}): missing name; will greet them generically.")
            guests.append({"guest_id": gid, "name": _clean(r["name"]), "email": email, "vip": vip})
    return event, guests, errors, warnings
