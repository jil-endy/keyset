"""Data for the dashboard's bento cards: the 12-month deadline timeline and rent received by month.

Pure functions over the models, so they can be tested without a web request.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta

from app.compliance import property_checks
from app.models import Property
from app.rules import CERT_LABELS, Status
from app.tenancy import legal_checks

HORIZON_DAYS = 365
SHORT_LABELS = {  # the timeline has little room, so certificates get their everyday names
    "gas_safety": "Gas safety",
    "eicr": "Electrical (EICR)",
    "epc": "Energy (EPC)",
}


@dataclass(frozen=True)
class TimelineDot:
    label: str
    address: str
    due: date
    status: Status
    x: float  # 0 = today (or already overdue), 100 = one year from today
    lane: int = 0  # dots close together are stacked in lanes 0, 1 and 2 so none hides another


@dataclass(frozen=True)
class MonthTotal:
    label: str   # "Jul"
    title: str   # "July 2026", for screen readers and tooltips
    total: float
    height: float  # 0 to 100, relative to the biggest month


def _position(due: date, today: date) -> float:
    days = (due - today).days
    return round(min(max(days, 0), HORIZON_DAYS) / HORIZON_DAYS * 100, 1)


def timeline(props: list[Property], today: date | None = None) -> list[TimelineDot]:
    """Every certificate expiry and tenancy deadline from now to a year ahead, soonest first.

    Anything already overdue is pinned to the start of the line; anything further than a year away is left off.
    """
    today = today or date.today()
    end = today + timedelta(days=HORIZON_DAYS)
    dots: list[TimelineDot] = []
    for prop in props:
        for check in property_checks(prop, today):
            if check.expiry and check.expiry <= end:
                label = SHORT_LABELS.get(check.cert_type.value, CERT_LABELS[check.cert_type])
                dots.append(TimelineDot(label, prop.address, check.expiry, check.status, _position(check.expiry, today)))
        for check in legal_checks(prop, today):
            if check.due and check.due <= end:
                dots.append(TimelineDot(check.label, prop.address, check.due, check.status, _position(check.due, today)))
    return _in_lanes(sorted(dots, key=lambda d: (d.due, d.label)))


MIN_GAP = 3.0  # percentage points of the line two dots in one lane must keep apart
LANES = 3


def _in_lanes(dots: list[TimelineDot]) -> list[TimelineDot]:
    last_x = [-100.0] * LANES
    placed = []
    for dot in dots:
        lane = next((i for i in range(LANES) if dot.x - last_x[i] >= MIN_GAP), min(range(LANES), key=lambda i: last_x[i]))
        last_x[lane] = dot.x
        placed.append(replace(dot, lane=lane))
    return placed


def timeline_months(today: date | None = None) -> list[tuple[float, str]]:
    """Tick marks for the first day of each of the next 12 months: (position 0 to 100, "Jan")."""
    today = today or date.today()
    ticks = []
    for ahead in range(1, 13):
        month = today.month - 1 + ahead
        first = date(today.year + month // 12, month % 12 + 1, 1)
        x = _position(first, today)
        if x < 100:
            ticks.append((x, first.strftime("%b")))
    return ticks


def _month_start(d: date, back: int) -> date:
    month = d.month - 1 - back
    return date(d.year + month // 12, month % 12 + 1, 1)


def rent_by_month(props: list[Property], today: date | None = None, months: int = 6) -> list[MonthTotal]:
    """Rent received in each of the last `months` calendar months, oldest first (this month included)."""
    today = today or date.today()
    starts = [_month_start(today, back) for back in range(months - 1, -1, -1)]
    totals = {s: 0.0 for s in starts}
    for prop in props:
        for payment in prop.rent_payments:
            key = date(payment.paid_on.year, payment.paid_on.month, 1)
            if key in totals:
                totals[key] += payment.amount_gbp
    biggest = max(totals.values(), default=0) or 1
    return [MonthTotal(s.strftime("%b"), s.strftime("%B %Y"), round(totals[s], 2), round(totals[s] / biggest * 100, 1))
            for s in starts]
