"""The dashboard's 12-month timeline and rent-by-month chart."""

from datetime import date

from app.dashboard import rent_by_month, timeline
from app.models import Certificate, Property, RentPayment
from app.rules import Status

TODAY = date(2026, 12, 5)


def prop(**kw) -> Property:
    p = Property(id=1, user_id=1, address="14 Elm Road", postcode="NW4 3AB", has_gas=True, **kw)
    return p


def cert(kind: str, expiry: date, **kw) -> Certificate:
    return Certificate(property_id=1, cert_type=kind, expiry_date=expiry, approved=True, **kw)


def test_empty_inputs():
    assert timeline([], TODAY) == []
    months = rent_by_month([], TODAY)
    assert [m.label for m in months] == ["Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    assert all(m.total == 0 and m.height == 0 for m in months)


def test_timeline_positions_and_horizon():
    p = prop()
    p.certificates = [
        cert("gas_safety", date(2027, 6, 5)),                      # about half a year away
        cert("eicr", date(2026, 11, 1), outcome="satisfactory"),   # already expired
        cert("epc", date(2028, 1, 10), epc_rating="C"),            # more than a year away: left off
    ]
    dots = timeline([p], TODAY)
    by_label = {d.label: d for d in dots}
    assert set(by_label) == {"Gas safety", "Electrical (EICR)"}
    assert 48 <= by_label["Gas safety"].x <= 51
    assert by_label["Electrical (EICR)"].x == 0
    assert by_label["Electrical (EICR)"].status is Status.EXPIRED
    assert dots[0].label == "Electrical (EICR)"  # soonest first
    assert all(d.address == "14 Elm Road" for d in dots)


def test_rent_by_month_totals_and_heights():
    p = prop()
    p.rent_payments = [
        RentPayment(property_id=1, paid_on=date(2026, 11, 3), amount_gbp=1000),
        RentPayment(property_id=1, paid_on=date(2026, 11, 20), amount_gbp=650),
        RentPayment(property_id=1, paid_on=date(2026, 10, 1), amount_gbp=825),
        RentPayment(property_id=1, paid_on=date(2025, 1, 1), amount_gbp=9999),  # too old: ignored
    ]
    months = {m.label: m for m in rent_by_month([p], TODAY)}
    assert months["Nov"].total == 1650 and months["Nov"].height == 100
    assert months["Oct"].total == 825 and months["Oct"].height == 50
    assert months["Nov"].title == "November 2026"
    assert months["Dec"].total == 0


def test_rent_months_cross_the_year():
    months = rent_by_month([], date(2027, 2, 10), months=4)
    assert [m.title for m in months] == ["November 2026", "December 2026", "January 2027", "February 2027"]


def test_close_dates_get_separate_lanes():
    from app.dashboard import timeline_months
    p = prop()
    p.certificates = [cert("gas_safety", date(2027, 3, 1)), cert("eicr", date(2027, 3, 2), outcome="satisfactory")]
    dots = timeline([p], TODAY)
    assert sorted(d.lane for d in dots) == [0, 1]
    ticks = timeline_months(TODAY)
    assert ticks[0][1] == "Jan" and len(ticks) == 12 and all(0 < x < 100 for x, _ in ticks)
