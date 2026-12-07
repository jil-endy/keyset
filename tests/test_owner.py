"""Owner dashboard, admin password check, payment safeguards, failure alerts and the health check."""

import importlib
import json
import time
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app import alerts, billing
from app.models import AdminAccessLog, ProcessedStripeEvent, SubscriptionEvent, User
from tests.test_app import PASSWORD, add_property, new_client, upload_and_approve
from tests.test_features import _signed, anon_post, stripe_env  # noqa: F401  (fixture)
from tests.test_upgrades import db


@pytest.fixture
def app_module(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "jil@example.com")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("EMAIL_BACKEND", "console")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    import app.auth
    import app.db
    import app.main
    importlib.reload(app.db)
    importlib.reload(app.auth)
    importlib.reload(app.main)
    alerts._last_sent.clear()
    return app.main


@pytest.fixture
def client(app_module):
    c = new_client(app_module)
    yield c
    c.__exit__(None, None, None)


@pytest.fixture
def sent_alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "send", lambda msg: sent.append((msg["To"], msg["Subject"], msg.get_content())))
    return sent


# ---------- owner dashboard ----------

def test_owner_pages_are_hidden_from_other_landlords(app_module):
    other = new_client(app_module, "someone@example.com")
    for path in ("/admin", "/admin/stats", "/admin/confirm"):
        assert other.get(path).status_code == 404
    assert other.post("/admin/confirm", data={"password": PASSWORD}).status_code == 404


def test_owner_must_reenter_password_and_visits_are_logged(app_module):
    landlord = new_client(app_module, "landlord@example.com")
    pid = add_property(landlord)
    upload_and_approve(landlord, pid, cert_type="gas_safety", issue_date="2026-01-15", expiry_date="2027-01-14",
                       reference="GSR-2026-88412")
    admin = new_client(app_module, "jil@example.com")
    r = admin.get("/admin", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/confirm?next=/admin"
    assert admin.post("/admin/confirm", data={"password": "wrong-password-here"}).status_code == 400
    r = admin.post("/admin/confirm", data={"password": PASSWORD, "next": "https://evil.example/"}, follow_redirects=False)
    assert r.headers["location"] == "/admin"  # never sends you off-site
    page = admin.get("/admin").text
    assert "Owner dashboard" in page and "landlord@example.com" in page
    assert "Approved a certificate" in page
    assert "14 Elm Road" not in page and "GSR-2026-88412" not in page  # never landlords' records
    with db() as s:
        logs = s.exec(select(AdminAccessLog)).all()
        assert [(l.admin_email, l.path) for l in logs] == [("jil@example.com", "/admin")]


def test_owner_password_check_is_rate_limited(app_module):
    admin = new_client(app_module, "jil@example.com")
    for _ in range(5):
        admin.post("/admin/confirm", data={"password": "wrong-password-here"})
    assert admin.post("/admin/confirm", data={"password": PASSWORD}).status_code == 429


def test_owner_stats_count_the_funnel_and_skip_demo_accounts(app_module):
    from app.owner import owner_stats
    a = new_client(app_module, "a@example.com")
    add_property(a)
    new_client(app_module, "b@example.com")
    TestClient(app_module.app).post("/demo")
    with db() as s:
        stats = owner_stats(s)
    assert stats["total"] == 2 and stats["new_today"] == 2 and stats["demo_now"] == 1
    funnel = dict(stats["funnel"])
    assert funnel["Created an account"] == 2 and funnel["Added a property"] == 1
    assert funnel["Used Keyset in the last 7 days"] == 2  # both signed up today


def test_last_active_is_recorded_once_a_day(client):
    with db() as s:
        assert s.exec(select(User)).one().last_seen_on == date.today()


# ---------- payments ----------

def _event(kind, obj, event_id=None, created=None):
    return json.dumps({"id": event_id, "type": kind, "created": created or int(time.time()),
                       "data": {"object": obj}}).encode()


def _send(client, payload):
    return anon_post(client, payload, _signed(payload, "whsec_test"))


def test_duplicate_stripe_events_are_handled_once(client, stripe_env, capsys):
    with db() as s:
        uid = s.exec(select(User)).one().id
    checkout = _event("checkout.session.completed", {"client_reference_id": str(uid), "customer": "cus_1",
                                                     "subscription": "sub_1", "metadata": {"interval": "month"}}, "evt_1")
    assert _send(client, checkout).json()["outcome"] == "done"
    assert _send(client, checkout).json()["outcome"] == "duplicate"
    with db() as s:
        assert [e.kind for e in s.exec(select(SubscriptionEvent)).all()] == ["subscribed"]
        assert s.get(ProcessedStripeEvent, "evt_1") is not None
    assert capsys.readouterr().out.count("Your Keyset subscription has started") == 1


def test_payment_that_arrives_before_checkout_is_not_lost(client, stripe_env):
    with db() as s:
        uid = s.exec(select(User)).one().id
    early = _event("invoice.paid", {"customer": "cus_9", "payment_intent": "pi_9", "amount_paid": 1500,
                                    "created": int(time.time()), "billing_reason": "subscription_create",
                                    "parent": {"subscription_details": {"metadata": {"user_id": str(uid)}}}}, "evt_a")
    assert _send(client, early).status_code == 200
    with db() as s:
        user = s.get(User, uid)
        assert user.stripe_customer_id == "cus_9" and user.last_payment_pence == 1500


def test_unmatched_early_payment_asks_stripe_to_retry(client, stripe_env):
    early = _event("invoice.paid", {"customer": "cus_unknown", "amount_paid": 1500}, "evt_b")
    assert _send(client, early).status_code == 503
    with db() as s:
        assert s.get(ProcessedStripeEvent, "evt_b") is None  # not marked done, so the retry is processed
    old = _event("invoice.paid", {"customer": "cus_unknown", "amount_paid": 1500}, "evt_c",
                 created=int(time.time()) - 5 * 86400)
    assert _send(client, old).status_code == 200  # very old and still unknown: stop retrying


def test_cooling_off_refund_loads_the_payment_from_stripe_when_missing(stripe_env, monkeypatch):
    def fake_http(method, path, data=None):
        stripe_env.append((method, path, data))
        if path.startswith("/invoices"):
            return {"data": [{"amount_paid": 1500, "payment_intent": "pi_7", "created": int(time.time())}]}
        return {}
    monkeypatch.setattr(billing, "_http", fake_http)
    user = User(id=1, email="x@example.com", password_hash="x", plan_status="active", plan_interval="month",
                stripe_subscription_id="sub_7", cooling_off_ends=date.today() + timedelta(days=10))

    class S:
        def add(self, *_): pass
        def commit(self): pass

    message = billing.cancel(S(), user)
    assert ("POST", "/refunds", {"payment_intent": "pi_7", "amount": "1500"}) in stripe_env
    assert "refunding £15.00" in message


def test_failed_refund_alerts_the_owner_and_tells_the_landlord(stripe_env, monkeypatch, sent_alerts):
    monkeypatch.setenv("ALERT_EMAIL", "owner@example.com")

    def fake_http(method, path, data=None):
        if path == "/refunds":
            raise OSError("Stripe is down")
        return {}
    monkeypatch.setattr(billing, "_http", fake_http)
    user = User(id=2, email="y@example.com", password_hash="x", plan_status="active", plan_interval="month",
                stripe_subscription_id="sub_8", cooling_off_ends=date.today() + timedelta(days=10),
                last_payment_pence=1500, last_payment_intent="pi_8", last_payment_on=date.today())
    events = []

    class S:
        def add(self, obj): events.append(obj)
        def commit(self): pass

    message = billing.cancel(S(), user)
    assert user.plan_status == "cancelled"
    assert "being processed" in message and "14 days" in message
    assert any(getattr(e, "kind", "") == "refund_failed" for e in events)
    assert sent_alerts and "Refund needs sending by hand" in sent_alerts[0][1]


def test_failed_card_payment_emails_the_landlord(client, stripe_env, capsys):
    with db() as s:
        user = s.exec(select(User)).one()
        user.stripe_customer_id = "cus_5"
        user.plan_status = "active"
        s.add(user)
        s.commit()
    _send(client, _event("invoice.payment_failed", {"customer": "cus_5"}, "evt_f"))
    out = capsys.readouterr().out
    assert "Your Keyset payment didn't go through" in out and "Update card" in out
    with db() as s:
        assert s.exec(select(User)).one().plan_status == "past_due"
    page = client.get("/billing").text
    assert "Update card" in page


def test_update_card_opens_stripe(client, stripe_env, monkeypatch):
    monkeypatch.setattr(billing, "_http", lambda m, p, d=None: {"url": "https://billing.stripe.test/p/1"})
    with db() as s:
        user = s.exec(select(User)).one()
        user.stripe_customer_id, user.plan_status = "cus_6", "active"
        s.add(user)
        s.commit()
    r = client.post("/billing/portal", follow_redirects=False)
    assert r.headers["location"] == "https://billing.stripe.test/p/1"


# ---------- alerts, errors and health ----------

def test_alerts_go_to_the_owner_at_most_once_an_hour(monkeypatch, sent_alerts):
    monkeypatch.setenv("ADMIN_EMAILS", "jil@example.com")
    monkeypatch.delenv("ALERT_EMAIL", raising=False)
    alerts._last_sent.clear()
    assert alerts.alert_owner("Something broke", "details")
    assert not alerts.alert_owner("Something broke", "again")
    assert sent_alerts == [("jil@example.com", "[Keyset alert] Something broke", "details\n")]


def test_unexpected_errors_show_a_calm_page_and_alert_the_owner(app_module, monkeypatch, sent_alerts):
    import app.main as main

    @main.app.get("/boom-test")
    def boom():
        raise RuntimeError("kaboom")

    with TestClient(main.app, raise_server_exceptions=False) as c:
        r = c.get("/boom-test", headers={"accept": "text/html"})
    assert r.status_code == 500 and "we&#39;ve been told" in r.text.lower()
    assert "kaboom" not in r.text  # no technical details for visitors
    assert sent_alerts and "RuntimeError" in sent_alerts[0][1] and "kaboom" in sent_alerts[0][2]


def test_daily_job_failures_alert_the_owner(app_module, monkeypatch, sent_alerts):
    monkeypatch.setenv("CRON_SECRET", "c" * 40)
    import app.reminders
    monkeypatch.setattr(app.reminders, "run_all", lambda session: ({"reminders": 1}, ["user 3: SMTPException"]))
    with TestClient(app_module.app) as c:
        r = c.post("/internal/cron/daily", headers={"Authorization": "Bearer " + "c" * 40})
    assert r.status_code == 500
    assert sent_alerts and "reminder email(s) failed" in sent_alerts[0][1]


def test_health_checks_the_database_and_uploads(app_module):
    with TestClient(app_module.app) as c:
        assert c.get("/health").json() == {"status": "ok"}


def test_security_txt_says_how_to_report_problems(app_module, monkeypatch):
    monkeypatch.setenv("CONTACT_EMAIL", "hello@keyset.example")
    with TestClient(app_module.app) as c:
        text = c.get("/.well-known/security.txt").text
    assert "Contact: mailto:hello@keyset.example" in text and "Expires: " in text


def test_old_access_logs_and_event_ids_are_deleted(app_module):
    from datetime import datetime, timezone
    from app.reminders import prune_old_records
    import app.db
    app.db.init_db()
    old = datetime.now(timezone.utc) - timedelta(days=800)
    with db() as s:
        s.add(AdminAccessLog(admin_email="jil@example.com", path="/admin", created_at=old))
        s.add(AdminAccessLog(admin_email="jil@example.com", path="/admin"))
        s.add(ProcessedStripeEvent(id="evt_old", created_at=old))
        s.commit()
        prune_old_records(s)
        assert len(s.exec(select(AdminAccessLog)).all()) == 1
        assert s.get(ProcessedStripeEvent, "evt_old") is None


def test_terms_and_privacy_describe_the_paid_service(app_module):
    with TestClient(app_module.app) as c:
        terms = c.get("/terms").text
        privacy = c.get("/privacy").text
    assert "&pound;15 a month" in terms and "&pound;150 a year" in terms
    assert "Cooling-off" in terms and "one step" in terms and "processor" in terms
    assert "free while we prepare for launch" not in terms
    assert "Stripe (payments)" in privacy and "Render (hosting)" in privacy and "6 years" in privacy
