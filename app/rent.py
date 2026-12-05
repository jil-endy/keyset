"""Rent tracking: what has fallen due, what has been paid, and whether a tenant is behind."""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING

from app.models import Property
from app.rules import Status

if TYPE_CHECKING:
    from app.tenancy import LegalCheck

PAYMENT_METHODS = {
    "bank_transfer": "Bank transfer",
    "standing_order": "Standing order",
    "universal_credit": "Universal Credit (paid to you)",
    "cash": "Cash",
    "other": "Other",
}
PERIOD_WORDS = {"monthly": "month", "weekly": "week", "four_weekly": "4 weeks"}


def _add_months(start: date, months: int) -> date:
    """Same day of the month, or the last day of shorter months (31 Jan -> 28 Feb -> 31 Mar)."""
    month_index = start.month - 1 + months
    year, month = start.year + month_index // 12, month_index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def tracking_start(prop: Property) -> date | None:
    return prop.rent_tracking_from or prop.tenancy_start


def due_dates(prop: Property, until: date) -> list[date]:
    """Every rent due date from the start of tracking up to and including `until`."""
    start = tracking_start(prop)
    if not start or not prop.rent_amount_gbp or start > until:
        return []
    dates, i = [], 0
    while True:
        if prop.rent_frequency == "weekly":
            d = start + timedelta(weeks=i)
        elif prop.rent_frequency == "four_weekly":
            d = start + timedelta(weeks=4 * i)
        else:
            d = _add_months(start, i)
        if d > until or i > 2000:
            return dates
        dates.append(d)
        i += 1


@dataclass
class RentPosition:
    start: date | None
    due_count: int = 0
    total_due: float = 0
    total_paid: float = 0
    next_due: date | None = None
    oldest_unpaid: date | None = None
    ledger: list[dict] = field(default_factory=list)

    @property
    def arrears(self) -> float:
        return round(max(self.total_due - self.total_paid, 0), 2)

    @property
    def credit(self) -> float:
        return round(max(self.total_paid - self.total_due, 0), 2)


def position(prop: Property, today: date | None = None) -> RentPosition:
    """Running balance: charges on each due date, payments as recorded (oldest debt is cleared first)."""
    today = today or date.today()
    dues = due_dates(prop, today)
    pos = RentPosition(start=tracking_start(prop))
    rent = round(prop.rent_amount_gbp or 0, 2)
    upcoming = due_dates(prop, today + timedelta(days=40))
    pos.next_due = next((d for d in upcoming if d > today), None)
    if not pos.start:
        return pos
    payments = sorted(prop.rent_payments, key=lambda p: (p.paid_on, p.id or 0))
    events = [(d, 0, "Rent due", rent, None) for d in dues]
    events += [(p.paid_on, 1, "Payment received", round(p.amount_gbp, 2), p) for p in payments]
    balance = 0.0
    for when, order, label, amount, payment in sorted(events, key=lambda e: (e[0], e[1])):
        balance += amount if order == 0 else -amount
        pos.ledger.append({"date": when, "label": label, "charge": amount if order == 0 else None,
                           "paid": amount if order == 1 else None, "balance": round(balance, 2),
                           "payment": payment})
    pos.due_count = len(dues)
    pos.total_due = round(rent * len(dues), 2)
    pos.total_paid = round(sum(p.amount_gbp for p in payments), 2)
    # The oldest due date not yet covered by payments (payments clear the oldest charge first).
    covered = pos.total_paid
    for d in dues:
        if covered + 0.005 >= rent:
            covered -= rent
        else:
            pos.oldest_unpaid = d
            break
    return pos


def alert_level(prop: Property, today: date | None = None) -> int:
    """0 nothing owed (or less than one payment), 1 at least a full payment behind."""
    pos = position(prop, today)
    rent = prop.rent_amount_gbp or 0
    return 1 if rent and pos.arrears + 0.005 >= rent else 0


def _money(value: float) -> str:
    return f"£{value:,.2f}"


def rent_check(prop: Property, today: date) -> "LegalCheck | None":
    from app.tenancy import LegalCheck

    if not prop.tenancy_start or not prop.rent_amount_gbp:
        return None
    pos = position(prop, today)
    link = f"/properties/{prop.id}/rent"
    if pos.due_count == 0:
        return None
    rent = prop.rent_amount_gbp
    if pos.arrears < 0.005:
        extra = f" {_money(pos.credit)} paid in advance." if pos.credit >= 0.01 else ""
        return LegalCheck("rent", "Rent", Status.OK, f"Up to date.{extra}", ok_label="Paid", link=link)
    behind = pos.arrears / rent
    since = f" since {pos.oldest_unpaid.day} {pos.oldest_unpaid:%b %Y}" if pos.oldest_unpaid else ""
    if behind < 1:
        return LegalCheck("rent", "Rent", Status.DUE_SOON,
                          f"{_money(pos.arrears)} still to pay{since}.", link=link)
    message = f"{_money(pos.arrears)} overdue{since}, about {behind:.1f} payments."
    return LegalCheck("rent", "Rent overdue", Status.OVERDUE, message, link=link)
