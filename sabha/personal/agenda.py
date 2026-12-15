"""Calendar for the personal agent.

Read: the calendar's private iCal address (Google Calendar: Settings > your calendar > "Secret address in iCal
format"), kept in personal.json calendar.ics_url (secret CALENDAR_ICS_URL). Repeating events are expanded for the
common rules (DAILY / WEEKLY with INTERVAL, COUNT, UNTIL, BYDAY; EXDATE skipped); MONTHLY/YEARLY repeat on the same day.
Write: an invitation (iCalendar METHOD:REQUEST) emailed from the owner's account; Google Calendar adds an invitation
to the calendar when it arrives (Settings > Event settings > "Add invitations to my calendar"). A full calendar API
(Google OAuth) is the later upgrade. Standard library only.
"""

from __future__ import annotations

import datetime as dt
import re
import urllib.request
import uuid
from zoneinfo import ZoneInfo

DAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_cache: dict[str, tuple[float, str]] = {}


def fetch(url: str, max_age: float = 300) -> str:
    import time
    url = url.replace("webcal://", "https://", 1)
    hit = _cache.get(url)
    if max_age > 0 and hit and time.time() - hit[0] < max_age:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Sabha calendar)"})
    with urllib.request.urlopen(req, timeout=25) as r:
        text = r.read().decode("utf-8", "replace")
    if "BEGIN:VCALENDAR" not in text:
        raise ValueError("URL did not return a valid iCal (.ics) feed — use Google Calendar's Secret address in iCal format.")
    _cache[url] = (time.time(), text)
    return text


def _unfold(text: str) -> list[str]:
    out: list[str] = []
    for line in text.replace("\r", "").split("\n"):
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
        elif line:
            out.append(line)
    return out


def _val(s: str) -> str:
    return s.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


def _when(prop: str, value: str, tz: ZoneInfo) -> tuple[dt.datetime, bool]:
    """(aware datetime, all_day) from a DTSTART/DTEND property."""
    params = dict(p.split("=", 1) for p in prop.split(";")[1:] if "=" in p)
    v = value.strip()
    if "VALUE=DATE" in prop or re.fullmatch(r"\d{8}", v):
        d = dt.datetime.strptime(v[:8], "%Y%m%d")
        return d.replace(tzinfo=tz), True
    if v.endswith("Z"):
        return dt.datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc), False
    zone = tz
    if params.get("TZID"):
        try:
            zone = ZoneInfo(params["TZID"].strip('"'))
        except Exception:  # noqa: BLE001 (a Windows zone name: fall back to the owner's zone)
            zone = tz
    return dt.datetime.strptime(v[:15], "%Y%m%dT%H%M%S").replace(tzinfo=zone), False


def parse(text: str, tz: ZoneInfo) -> list[dict]:
    events, cur = [], None
    for line in _unfold(text):
        if line == "BEGIN:VEVENT":
            cur = {"exdates": []}
            continue
        if line == "END:VEVENT":
            if cur and cur.get("start"):
                events.append(cur)
            cur = None
            continue
        if cur is None or ":" not in line:
            continue
        prop, value = line.split(":", 1)
        name = prop.split(";")[0].upper()
        try:
            if name == "DTSTART":
                cur["start"], cur["all_day"] = _when(prop, value, tz)
            elif name == "DTEND":
                cur["end"], _ = _when(prop, value, tz)
            elif name == "SUMMARY":
                cur["title"] = _val(value)
            elif name == "LOCATION":
                cur["location"] = _val(value)
            elif name == "DESCRIPTION":
                cur["notes"] = _val(value)[:600]
            elif name == "RRULE":
                cur["rrule"] = dict(p.split("=", 1) for p in value.split(";") if "=" in p)
            elif name == "EXDATE":
                for v in value.split(","):
                    cur["exdates"].append(_when(prop, v, tz)[0])
            elif name == "STATUS":
                cur["status"] = value.strip().lower()
            elif name == "UID":
                cur["uid"] = value.strip()
        except ValueError:
            continue
    return events


def _occurrences(ev: dict, lo: dt.datetime, hi: dt.datetime) -> list[dt.datetime]:
    start = ev["start"]
    rule = ev.get("rrule")
    if not rule:
        return [start]
    freq = rule.get("FREQ", "")
    step = max(1, int(rule.get("INTERVAL") or 1))
    count = int(rule["COUNT"]) if rule.get("COUNT", "").isdigit() else None
    until = None
    if rule.get("UNTIL"):
        try:
            until = _when("UNTIL", rule["UNTIL"], start.tzinfo)[0]
        except ValueError:
            until = None
    out, n, k = [], 0, 0
    byday = [DAYS[d[-2:]] for d in rule.get("BYDAY", "").split(",") if d[-2:] in DAYS] if freq == "WEEKLY" else []
    while k < 3000:
        if freq == "DAILY":
            cands = [start + dt.timedelta(days=k * step)]
        elif freq == "WEEKLY":
            week0 = start - dt.timedelta(days=start.weekday())
            base = week0 + dt.timedelta(weeks=k * step)
            cands = sorted(base + dt.timedelta(days=d) for d in (byday or [start.weekday()]))
            cands = [c for c in cands if c >= start]
        elif freq == "MONTHLY":
            y, m = divmod(start.month - 1 + k * step, 12)
            try:
                cands = [start.replace(year=start.year + y, month=m + 1)]
            except ValueError:
                cands = []
        elif freq == "YEARLY":
            try:
                cands = [start.replace(year=start.year + k * step)]
            except ValueError:
                cands = []
        else:
            return [start]
        k += 1
        for c in cands:
            if (until and c > until) or (count is not None and n >= count) or c > hi:
                return out
            n += 1
            if c >= lo - dt.timedelta(days=1) and c not in ev["exdates"]:
                out.append(c)
    return out


def upcoming(url: str, tz_name: str = "Asia/Kolkata", days: float = 1.0, start: dt.datetime | None = None,
             fresh: bool = False) -> list[dict]:
    tz = ZoneInfo(tz_name)
    lo = start or dt.datetime.now(tz)
    if start is None and days >= 1:  # "today" means from midnight, not from now
        lo = lo.replace(hour=0, minute=0, second=0, microsecond=0)
    hi = lo + dt.timedelta(days=days)
    rows = []
    for ev in parse(fetch(url, max_age=0 if fresh else 300), tz):
        if ev.get("status") == "cancelled":
            continue
        length = (ev.get("end") or ev["start"] + dt.timedelta(hours=0 if ev.get("all_day") else 1)) - ev["start"]
        for s in _occurrences(ev, lo, hi):
            e = s + length
            if e > lo and s < hi:
                s_l, e_l = s.astimezone(tz), e.astimezone(tz)
                rows.append({"title": ev.get("title") or "(no title)", "start": s_l.isoformat(timespec="minutes"),
                             "end": e_l.isoformat(timespec="minutes"), "all_day": bool(ev.get("all_day")),
                             "location": ev.get("location") or "", "notes": ev.get("notes") or "", "_s": s_l})
    rows.sort(key=lambda r: r["_s"])
    for r in rows:
        r.pop("_s")
    return rows


def invite(title: str, start: dt.datetime, end: dt.datetime, organizer: str, attendees: list[str],
           location: str = "", notes: str = "") -> str:
    """An iCalendar METHOD:REQUEST invitation."""
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

    def z(t: dt.datetime) -> str:
        return t.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Sabha//personal agent//EN", "METHOD:REQUEST", "BEGIN:VEVENT",
             f"UID:{uuid.uuid4()}@sabha", f"DTSTAMP:{z(dt.datetime.now(dt.timezone.utc))}", f"DTSTART:{z(start)}",
             f"DTEND:{z(end)}", f"SUMMARY:{esc(title)}", f"ORGANIZER:mailto:{organizer}"]
    lines += [f"ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION;ROLE=REQ-PARTICIPANT:mailto:{a}" for a in attendees]
    if location:
        lines.append(f"LOCATION:{esc(location)}")
    if notes:
        lines.append(f"DESCRIPTION:{esc(notes)}")
    lines += ["STATUS:CONFIRMED", "SEQUENCE:0", "END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def parse_local(s: str, tz_name: str) -> dt.datetime:
    """'2026-12-08 15:30' / '2026-12-08T15:30' / with an offset -> aware datetime in the owner's zone."""
    s = str(s or "").strip().replace(" ", "T", 1)
    t = dt.datetime.fromisoformat(s)
    return t if t.tzinfo else t.replace(tzinfo=ZoneInfo(tz_name))
