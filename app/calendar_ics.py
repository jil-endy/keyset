"""Build an .ics calendar of renewal dates that landlords can add to Google, Outlook or Apple Calendar."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def build_ics(events: list[dict]) -> str:
    """events: [{"uid": str, "date": date, "summary": str, "description": str}]"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Keyset//EN",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:Rental compliance",
    ]
    for e in events:
        d: date = e["date"]
        lines += [
            "BEGIN:VEVENT",
            f"UID:{e['uid']}@landlord-ops",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{d:%Y%m%d}",
            f"DTEND;VALUE=DATE:{(d + timedelta(days=1)):%Y%m%d}",
            f"SUMMARY:{_escape(e['summary'])}",
            f"DESCRIPTION:{_escape(e.get('description', ''))}",
            "BEGIN:VALARM",
            "TRIGGER:-P30D",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{_escape(e['summary'])} in 30 days",
            "END:VALARM",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"
