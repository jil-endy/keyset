"""Deposit, written terms, HMO licence and Right to Rent checks."""

from datetime import date, timedelta

from sqlmodel import Session, select

from app.models import Property, RightToRentCheck, User
from app.reminders import reminders_for_user
from app.rules import Status
from app.tenancy import deposit_cap, follow_up_date, legal_checks
from tests.test_app import add_property, app_module, client, new_client  # noqa: F401  (fixtures)

TODAY = date(2026, 11, 25)


def prop(**kw):
    base = dict(user_id=1, address="14 Elm Road", postcode="NW4 3AB", rent_amount_gbp=1300, rent_frequency="monthly")
    base.update(kw)
    p = Property(**base)
    p.right_to_rent = kw.pop("right_to_rent", [])
    return p


def by_key(checks, key):
    return [c for c in checks if c.key == key]


# ---------- rules ----------

def test_empty_property_has_no_tenancy_checks():
    assert legal_checks(prop(), TODAY) == []


def test_let_property_asks_for_terms_and_right_to_rent():
    checks = legal_checks(prop(tenancy_start=TODAY), TODAY)
    assert by_key(checks, "written_terms")[0].status is Status.MISSING
    assert by_key(checks, "right_to_rent")[0].status is Status.MISSING
    assert not by_key(checks, "deposit_protection")  # no deposit recorded


def test_deposit_countdown_then_overdue():
    p = prop(tenancy_start=TODAY, deposit_amount_gbp=1500, deposit_received_on=TODAY - timedelta(days=20))
    c = by_key(legal_checks(p, TODAY), "deposit_protection")[0]
    assert c.status is Status.DUE_SOON and c.due == TODAY + timedelta(days=10) and "in 10 days" in c.message
    c = by_key(legal_checks(p, TODAY + timedelta(days=11)), "deposit_protection")[0]
    assert c.status is Status.OVERDUE


def test_deposit_protected_in_time_and_late():
    received = date(2026, 10, 1)
    ok = prop(tenancy_start=received, deposit_amount_gbp=1500, deposit_received_on=received,
              deposit_protected_on=date(2026, 10, 31), deposit_scheme="dps", prescribed_info_on=date(2026, 10, 31))
    checks = legal_checks(ok, TODAY)
    assert by_key(checks, "deposit_protection")[0].status is Status.OK
    assert "Deposit Protection Service" in by_key(checks, "deposit_protection")[0].message
    assert by_key(checks, "prescribed_info")[0].status is Status.OK
    late = prop(tenancy_start=received, deposit_amount_gbp=1500, deposit_received_on=received,
                deposit_protected_on=date(2026, 11, 1))
    assert by_key(legal_checks(late, TODAY), "deposit_protection")[0].status is Status.FAILS_STANDARD


def test_deposit_cap_five_and_six_weeks():
    assert deposit_cap(prop(rent_amount_gbp=1300)) == 1500.0          # £15,600 a year: 5 weeks
    assert deposit_cap(prop(rent_amount_gbp=5000)) == round(60000 / 52 * 6, 2)  # £60k a year: 6 weeks
    over = prop(tenancy_start=TODAY, deposit_amount_gbp=1600, deposit_received_on=TODAY)
    assert by_key(legal_checks(over, TODAY), "deposit_cap")[0].status is Status.FAILS_STANDARD
    assert not by_key(legal_checks(prop(tenancy_start=TODAY, deposit_amount_gbp=1500,
                                        deposit_received_on=TODAY), TODAY), "deposit_cap")


def test_hmo_licence_statuses():
    assert legal_checks(prop(hmo_licence_required=False), TODAY) == []
    assert legal_checks(prop(hmo_licence_required=True), TODAY)[0].status is Status.MISSING
    soon = legal_checks(prop(hmo_licence_required=True, hmo_licence_expiry=TODAY + timedelta(days=45)), TODAY)[0]
    assert soon.status is Status.DUE_SOON and "renew" in soon.message
    assert legal_checks(prop(hmo_licence_required=True, hmo_licence_expiry=TODAY - timedelta(days=1)),
                        TODAY)[0].status is Status.EXPIRED
    assert legal_checks(prop(hmo_licence_required=True, hmo_licence_expiry=date(2029, 1, 1)),
                        TODAY)[0].status is Status.OK


def test_right_to_rent_follow_up_is_later_of_end_or_twelve_months():
    early_end = RightToRentCheck(property_id=1, tenant_name="A", checked_on=date(2026, 1, 10),
                                 time_limited=True, permission_ends=date(2026, 6, 1))
    assert follow_up_date(early_end) == date(2027, 1, 10)
    late_end = RightToRentCheck(property_id=1, tenant_name="A", checked_on=date(2026, 1, 10),
                                time_limited=True, permission_ends=date(2028, 3, 1))
    assert follow_up_date(late_end) == date(2028, 3, 1)
    unlimited = RightToRentCheck(property_id=1, tenant_name="A", checked_on=date(2026, 1, 10))
    assert follow_up_date(unlimited) is None


def test_right_to_rent_newest_check_replaces_older_one():
    old = RightToRentCheck(id=1, property_id=1, tenant_name="Ada Obi", checked_on=date(2025, 11, 1),
                           time_limited=True, permission_ends=date(2025, 12, 1))
    new = RightToRentCheck(id=2, property_id=1, tenant_name="ada obi ", checked_on=date(2026, 11, 20))
    checks = by_key(legal_checks(prop(tenancy_start=date(2025, 11, 1), right_to_rent=[old, new]), TODAY), "right_to_rent")
    assert len(checks) == 1 and checks[0].status is Status.OK


def test_right_to_rent_overdue():
    c = RightToRentCheck(property_id=1, tenant_name="Ada", checked_on=date(2025, 10, 1),
                         time_limited=True, permission_ends=date(2025, 11, 1))
    checks = by_key(legal_checks(prop(tenancy_start=date(2025, 10, 1), right_to_rent=[c]), TODAY), "right_to_rent")
    assert checks[0].status is Status.OVERDUE and checks[0].label == "Right to Rent (Ada)"


# ---------- pages ----------

def test_save_tenancy_and_dashboard_shows_deadline(client):
    pid = add_property(client)
    received = date.today() - timedelta(days=25)
    r = client.post(f"/properties/{pid}/tenancy", data={
        "tenancy_start": received.isoformat(), "deposit_amount_gbp": "£1,500",
        "deposit_received_on": received.isoformat(), "written_terms_on": received.isoformat(),
    })
    assert r.status_code == 200 and "Tenancy details saved" in r.text
    assert "Protect the deposit by" in r.text and "Deposit prescribed information" in r.text
    dash = client.get("/").text
    assert "Due soon" in dash or "Overdue" in dash or "Missing" in dash


def test_tenancy_form_rejects_bad_input(client):
    pid = add_property(client)
    r = client.post(f"/properties/{pid}/tenancy", data={"deposit_amount_gbp": "lots"})
    assert r.status_code == 400 and "amount in pounds" in r.text
    r = client.post(f"/properties/{pid}/tenancy", data={
        "deposit_received_on": "2026-10-10", "deposit_protected_on": "2026-10-01"})
    assert r.status_code == 400 and "before you received" in r.text
    r = client.post(f"/properties/{pid}/tenancy", data={"tenancy_start": "1066-10-14"})
    assert r.status_code == 400


def test_right_to_rent_add_and_remove(client):
    pid = add_property(client)
    client.post(f"/properties/{pid}/tenancy", data={"tenancy_start": "2026-09-01"})
    r = client.post(f"/properties/{pid}/right-to-rent", data={
        "tenant_name": "Ada Obi", "checked_on": "2026-08-25", "time_limited": "yes"})
    assert r.status_code == 400 and "permission to stay ends" in r.text
    r = client.post(f"/properties/{pid}/right-to-rent", data={
        "tenant_name": "Ada Obi", "checked_on": "2026-08-25", "time_limited": "yes", "permission_ends": "2028-02-01"})
    assert r.status_code == 200 and "Ada Obi" in r.text and "Time-limited" in r.text
    assert "Follow-up due 1 Feb 2028" in client.get(f"/properties/{pid}").text
    check_id = int(r.text.split('action="/right-to-rent/')[1].split("/")[0])
    r = client.post(f"/right-to-rent/{check_id}/delete")
    assert "Removed Ada Obi" in r.text


def test_other_landlord_cannot_touch_tenancy(app_module):
    owner = new_client(app_module)
    pid = add_property(owner)
    owner.post(f"/properties/{pid}/right-to-rent", data={"tenant_name": "Ada", "checked_on": "2026-08-25"})
    other = new_client(app_module, email="other@example.com")
    assert other.get(f"/properties/{pid}/tenancy").status_code == 404
    assert other.post(f"/properties/{pid}/tenancy", data={"tenancy_start": "2026-01-01"}).status_code == 404
    assert other.post(f"/properties/{pid}/right-to-rent",
                      data={"tenant_name": "X", "checked_on": "2026-08-25"}).status_code == 404
    assert other.post("/right-to-rent/1/delete").status_code == 404
    assert "Ada" in owner.get(f"/properties/{pid}/tenancy").text


def test_delete_property_removes_right_to_rent_records(client, app_module):
    pid = add_property(client)
    client.post(f"/properties/{pid}/right-to-rent", data={"tenant_name": "Ada", "checked_on": "2026-08-25"})
    r = client.post(f"/properties/{pid}/delete", data={"confirm": "yes"})
    assert r.status_code == 200
    import app.db
    with Session(app.db.engine) as s:
        assert s.exec(select(RightToRentCheck)).all() == []


def test_reminders_include_tenancy_deadlines(client, app_module):
    pid = add_property(client)
    received = date.today() - timedelta(days=23)  # 7 days left: a reminder day
    client.post(f"/properties/{pid}/tenancy", data={
        "tenancy_start": received.isoformat(), "deposit_amount_gbp": "1000", "deposit_received_on": received.isoformat()})
    import app.db
    with Session(app.db.engine) as s:
        user = s.exec(select(User)).first()
        found = reminders_for_user(user, date.today())
    labels = {r.label for r in found}
    assert {"Deposit protection", "Deposit prescribed information"} <= labels
    r = next(r for r in found if r.label == "Deposit protection")
    assert r.days_left == 7 and r.deadline_word == "is due"


def test_calendar_includes_tenancy_deadlines(client):
    pid = add_property(client)
    client.post(f"/properties/{pid}/tenancy", data={"hmo_licence_required": "true", "hmo_licence_expiry": "2029-03-01"})
    ics = client.get("/calendar.ics").text
    assert "Renew: HMO licence" in ics and "20290301" in ics
