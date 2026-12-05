"""Repair log deadlines.

Emergency and damp-and-mould timescales follow Awaab's Law, which applies to social housing from
27 October 2025 (emergency hazards: investigate and make safe within 24 hours; significant hazards:
investigate within 10 working days, written summary within 3 working days of the investigation,
safety work within 5 working days of it). The government plans to extend Awaab's Law to private
renting, so for private landlords these are good practice for now. Urgent and routine timescales
are our suggestions, not legal deadlines.
"""

from __future__ import annotations

from datetime import date, timedelta

from app.models import Property, RepairRequest
from app.rules import Status

CATEGORIES = {
    "emergency": {
        "label": "Emergency",
        "hint": "Immediate danger: gas smell, exposed wiring, flooding, no heating in cold weather, an unsafe front door.",
        "rule": "Make safe within 24 hours (Awaab's Law timescale).",
    },
    "damp_mould": {
        "label": "Significant damp or mould",
        "hint": "Damp or mould that could affect someone's health, especially children or older people.",
        "rule": "Investigate within 10 working days, send a written summary within 3 working days of that, "
                "and make safe within 5 working days of the investigation (Awaab's Law timescales).",
    },
    "urgent": {
        "label": "Urgent",
        "hint": "No hot water, a boiler fault, a roof leak, a broken toilet when it's the only one.",
        "rule": "Fix within 3 working days (our suggested timescale).",
    },
    "routine": {
        "label": "Routine",
        "hint": "Dripping taps, sticking doors, minor wear and tear.",
        "rule": "Fix within 28 days (our suggested timescale).",
    },
}

# Bank holidays in England, which don't count as working days.
BANK_HOLIDAYS = {
    date(2025, 12, 25), date(2025, 12, 26),
    date(2026, 1, 1), date(2026, 4, 3), date(2026, 4, 6), date(2026, 5, 4), date(2026, 5, 25),
    date(2026, 8, 31), date(2026, 12, 25), date(2026, 12, 28),
    date(2027, 1, 1), date(2027, 3, 26), date(2027, 3, 29), date(2027, 5, 3), date(2027, 5, 31),
    date(2027, 8, 30), date(2027, 12, 27), date(2027, 12, 28),
    date(2028, 1, 3), date(2028, 4, 14), date(2028, 4, 17), date(2028, 5, 1), date(2028, 5, 29),
    date(2028, 8, 28), date(2028, 12, 25), date(2028, 12, 26),
}


def is_working_day(day: date) -> bool:
    return day.weekday() < 5 and day not in BANK_HOLIDAYS


def add_working_days(start: date, days: int) -> date:
    """The day after `start` is day 1 (as in the Awaab's Law guidance)."""
    day, counted = start, 0
    while counted < days:
        day += timedelta(days=1)
        if is_working_day(day):
            counted += 1
    return day


def next_step(repair: RepairRequest) -> tuple[str, date] | None:
    """What still needs doing for an open repair, and by when. None once nothing is outstanding."""
    if repair.completed_on:
        return None
    reported = repair.reported_on
    if repair.category == "emergency":
        if not repair.made_safe_on:
            return "Make safe", reported + timedelta(days=1)
        return None
    if repair.category == "damp_mould":
        if not repair.investigated_on:
            return "Investigate", add_working_days(reported, 10)
        if not repair.summary_sent_on:
            return "Send the tenant a written summary", add_working_days(repair.investigated_on, 3)
        if not repair.made_safe_on:
            return "Make safe", add_working_days(repair.investigated_on, 5)
        return None
    if repair.category == "urgent":
        return "Fix", add_working_days(reported, 3)
    return "Fix", reported + timedelta(days=28)


def missed_steps(repair: RepairRequest) -> list[str]:
    """Steps that were done, but later than the timescale."""
    late = []
    if repair.category == "emergency" and repair.made_safe_on and repair.made_safe_on > repair.reported_on + timedelta(days=1):
        late.append("made safe after 24 hours")
    if repair.category == "damp_mould":
        if repair.investigated_on and repair.investigated_on > add_working_days(repair.reported_on, 10):
            late.append("investigated after 10 working days")
        if repair.investigated_on and repair.summary_sent_on and \
                repair.summary_sent_on > add_working_days(repair.investigated_on, 3):
            late.append("summary sent after 3 working days")
        if repair.investigated_on and repair.made_safe_on and \
                repair.made_safe_on > add_working_days(repair.investigated_on, 5):
            late.append("made safe after 5 working days")
    return late


def repair_status(repair: RepairRequest, today: date) -> Status:
    step = next_step(repair)
    if step is None:
        return Status.OK
    return Status.OVERDUE if step[1] < today else Status.DUE_SOON


def repair_checks(prop: Property, today: date) -> list:
    from app.tenancy import LegalCheck

    checks = []
    for repair in sorted(prop.repairs, key=lambda r: r.reported_on):
        step = next_step(repair)
        if step is None:
            continue
        action, due = step
        days = (due - today).days
        when = "today" if days == 0 else ("was due " if days < 0 else "") + f"{due.day} {due:%b %Y}"
        status = Status.OVERDUE if days < 0 else Status.DUE_SOON
        message = f"{action}: {'by ' if days >= 0 else ''}{when}. Reported {repair.reported_on.day} {repair.reported_on:%b %Y}."
        checks.append(LegalCheck("repair", f"Repair: {repair.title}", status, message, due,
                                 link=f"/properties/{prop.id}/repairs"))
    return checks
