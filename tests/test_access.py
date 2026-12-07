"""The free trial: when it starts, what it locks, the emails, and that it never applies while payments are off."""

from datetime import date, timedelta

import pytest
from sqlmodel import select

from app import access
from app.models import User
from tests.test_app import PASSWORD, add_property, app_module, client, new_client  # noqa: F401
from tests.test_features import stripe_env  # noqa: F401  (fixture)
from tests.test_upgrades import db


def _set(**fields):
    with db() as s:
        user = s.exec(select(User)).one()
        for k, v in fields.items():
            setattr(user, k, v)
        s.add(user)
        s.commit()


def test_no_trial_and_no_limits_while_payments_are_off(client):
    with db() as s:
        assert s.exec(select(User)).one().trial_ends_on is None
    assert "Free trial" not in client.get("/").text
    assert add_property(client)  # still free


def test_trial_starts_when_payments_are_on(app_module, stripe_env):
    c = new_client(app_module)
    with db() as s:
        user = s.exec(select(User)).one()
        assert user.trial_ends_on == date.today() + timedelta(days=14)
    page = c.get("/").text
    assert "Free trial" in page and "14 days left" in page


def test_existing_accounts_get_their_trial_when_payments_switch_on(client, stripe_env):
    with db() as s:
        access.start_missing_trials(s, date.today())
        assert s.exec(select(User)).one().trial_ends_on == date.today() + timedelta(days=14)


def test_after_the_trial_reading_works_but_changes_need_a_plan(app_module, stripe_env):
    c = new_client(app_module)
    pid = add_property(c)
    _set(trial_ends_on=date.today() - timedelta(days=1))
    page = c.get("/").text
    assert "Your free trial has ended" in page
    assert c.get(f"/properties/{pid}").status_code == 200           # can still see records
    assert c.get("/settings/export.zip").status_code == 200          # and take everything with them
    r = c.post("/properties", data={"address": "2 New Road", "postcode": "nw4 1aa", "bedrooms": 1, "occupants": 1,
                                    "rent_amount_gbp": 900, "rent_frequency": "monthly"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/billing"
    assert "Your free trial ended on" in c.get("/billing").text
    # paying again unlocks everything
    _set(plan_status="active")
    assert c.post("/properties", data={"address": "2 New Road", "postcode": "nw4 1aa", "bedrooms": 1, "occupants": 1,
                                       "rent_amount_gbp": 900, "rent_frequency": "monthly"},
                  follow_redirects=False).headers["location"] != "/billing"


def test_account_deletion_and_settings_stay_open_after_the_trial(app_module, stripe_env):
    c = new_client(app_module)
    _set(trial_ends_on=date.today() - timedelta(days=30))
    r = c.post("/settings/delete-account", data={"password": PASSWORD}, follow_redirects=False)
    assert r.headers["location"] != "/billing"
    with db() as s:
        assert s.exec(select(User)).first() is None


@pytest.mark.parametrize("status,renews,can", [
    ("past_due", None, True),                                  # Stripe is retrying: keep access
    ("cancelling", date.today() + timedelta(days=5), True),    # paid until then
    ("cancelling", date.today() - timedelta(days=1), False),   # paid period over
    ("cancelled", None, False),
])
def test_access_follows_the_subscription(stripe_env, status, renews, can):
    user = User(email="x@example.com", password_hash="x", plan_status=status, renews_on=renews,
                trial_ends_on=date.today() - timedelta(days=60))
    assert access.can_edit(user) is can


def test_trial_emails_go_once_each_and_reminders_stop(app_module, stripe_env, capsys):
    from app.reminders import run
    c = new_client(app_module)  # noqa: F841
    today = date.today()
    _set(trial_ends_on=today + timedelta(days=2))
    with db() as s:
        assert access.send_trial_notices(s, today, "https://k.example") == 1
        assert access.send_trial_notices(s, today, "https://k.example") == 0
        assert access.send_trial_notices(s, today + timedelta(days=3), "https://k.example") == 1  # the day after
        assert access.send_trial_notices(s, today + timedelta(days=4), "https://k.example") == 0
    out = capsys.readouterr().out
    assert "Your Keyset free trial ends soon" in out and "Your Keyset free trial has ended" in out
    assert "nothing is charged" in out
    with db() as s:
        user = s.exec(select(User)).one()
        assert not access.can_edit(user, today + timedelta(days=3))


def test_landing_and_terms_explain_the_trial(app_module):
    from fastapi.testclient import TestClient
    with TestClient(app_module.app) as c:
        assert "free for 14 days" in c.get("/").text
        assert "never turns into a paid plan by itself" in c.get("/terms").text
