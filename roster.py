"""Load and validate one event's roster: one workbook, or several files that hold its sheets. Never raises: returns errors."""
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


MAX_FILES = 10


def _open(data):
    """bytes -> (workbook, None) or (None, exception name)."""
    try:
        return openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=False), None
    except Exception as e:  # openpyxl raises assorted types on junk input
        return None, type(e).__name__


def load(data):
    """data: bytes of one .xlsx, or a list of (filename, bytes) when the sheets come in separate files.
    Returns (event, guests, errors, warnings)."""
    if isinstance(data, (list, tuple)):
        return _load_many(list(data))
    errors, warnings = [], []
    if not data:
        return None, [], ["The uploaded file is empty."], warnings
    wb, err = _open(data)
    if err:
        return None, [], [f"Could not read the file as an Excel workbook (.xlsx): {err}."], warnings

    gws, ews = _find_sheet(wb, "guests", GUEST_COLS), _find_sheet(wb, "event", EVENT_COLS)
    if gws is None:
        errors.append("Missing sheet 'Guests'.")
    if ews is None:
        errors.append("Missing sheet 'Event'.")
    if gws is not None and gws is ews:
        errors.append("Could not tell the 'Guests' and 'Event' sheets apart.")
        return None, [], errors, warnings
    event = _event(ews, ews.title, errors, warnings) if ews is not None else None
    guests = _guests([("", gws)], errors, warnings) if gws is not None else []
    return event, guests, errors, warnings


def _load_many(files):
    """Sheets split across files: exactly one Event sheet; Guests sheets from every file are combined."""
    errors, warnings = [], []
    if not files:
        return None, [], ["No files were uploaded."], warnings
    if len(files) > MAX_FILES:
        return None, [], [f"Too many files ({len(files)}); upload at most {MAX_FILES}."], warnings
    if len(files) == 1:
        return load(files[0][1])  # one file behaves exactly like a plain upload
    events, sheets = [], []
    for i, (name, data) in enumerate(files):
        name = str(name or f"file {i + 1}")
        if not data:
            errors.append(f"File '{name}' is empty.")
            continue
        wb, err = _open(data)
        if err:
            errors.append(f"File '{name}': could not read it as an Excel workbook (.xlsx): {err}.")
            continue
        gws, ews = _find_sheet(wb, "guests", GUEST_COLS), _find_sheet(wb, "event", EVENT_COLS)
        if gws is not None and gws is ews:
            errors.append(f"File '{name}': could not tell the 'Guests' and 'Event' sheets apart.")
            continue
        if gws is None and ews is None:
            errors.append(f"File '{name}' has neither a 'Guests' nor an 'Event' sheet.")
        if ews is not None:
            events.append((name, ews))
        if gws is not None:
            sheets.append((name, gws))
    if not events:
        errors.append("Missing sheet 'Event' (none of the uploaded files has one).")
    elif len(events) > 1:
        errors.append(f"More than one file has an 'Event' sheet ({', '.join(n for n, _ in events)}); upload one event at a time.")
    if not sheets:
        errors.append("Missing sheet 'Guests' (none of the uploaded files has one).")
    event = _event(events[0][1], f"{events[0][1].title} ({events[0][0]})", errors, warnings) if len(events) == 1 else None
    guests = _guests(sheets, errors, warnings) if sheets else []
    return event, guests, errors, warnings


def _event(ews, label, errors, warnings):
    event = None
    n = len(errors)
    erows = _rows(ews, EVENT_COLS, label, errors)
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
    return event


def _guests(sheets, errors, warnings):
    """sheets: [(filename, worksheet)]; filename '' for a single upload (messages then match the one-file wording)."""
    guests, seen_ids, seen_emails = [], {}, {}
    n = len(errors)
    grows = []
    for name, ws in sheets:
        tag = f"'{name}' " if name else ""
        grows += [(tag, r) for r in _rows(ws, GUEST_COLS, f"{ws.title} ({name})" if name else ws.title, errors)]
    if not grows and len(errors) == n:
        errors.append("The guest list is empty.")
    for tag, r in grows:
        row, at = r["_row"], f"{tag}row {r['_row']}"
        gid, email = _clean(r["guest_id"]), _clean(r["email"]).lower()
        vip_raw = _clean(r["vip"]).lower()
        if not gid:
            errors.append(f"Guests {at}: missing guest_id.")
        elif gid in seen_ids:
            errors.append(f"Guests {at}: duplicate guest_id '{gid}' (also on {seen_ids[gid]}).")
        else:
            seen_ids[gid] = at
        if not email:
            errors.append(f"Guests {at} ({gid or 'no id'}): missing email.")
        elif not EMAIL_RE.match(email):
            errors.append(f"Guests {at} ({gid or 'no id'}): '{email}' is not a valid email address.")
        elif email in seen_emails:
            errors.append(f"Guests {at} ({gid or 'no id'}): email '{email}' is also used by {seen_emails[email]}; replies could not be told apart.")
        else:
            seen_emails[email] = gid or at
        if vip_raw in VIP_YES:
            vip = True
        elif vip_raw in VIP_NO:
            vip = False
        else:
            vip = False
            errors.append(f"Guests {at} ({gid or 'no id'}): vip must be Yes or No (got '{_clean(r['vip'])}').")
        if not _clean(r["name"]):
            warnings.append(f"Guests {at} ({gid}): missing name; will greet them generically.")
        guests.append({"guest_id": gid, "name": _clean(r["name"]), "email": email, "vip": vip})
    return guests
