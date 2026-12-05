"""Rent, repairs, inventories, sending certificates, certificate-first set-up and billing."""

import hashlib
import hmac
import io
import json
import time
import zipfile
from datetime import date, timedelta

import pytest
from sqlmodel import select

from app import billing
from app.extract import find_address, split_address
from app.models import (Certificate, EvidenceEntry, Property, RentPayment, RepairRequest, SubscriptionEvent,
                        Transaction, User)
from app.rent import alert_level, due_dates, position
from app.repairs import add_working_days, next_step
from tests.test_app import add_property, app_module, client, new_client, upload_and_approve  # noqa: F401
from tests.test_upgrades import db


def png_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 120, 80)).save(buf, "PNG")
    return buf.getvalue()


def let(client, pid, start, **extra):
    data = {"tenancy_start": start.isoformat(), **extra}
    assert client.post(f"/properties/{pid}/tenancy", data=data, follow_redirects=False).status_code == 303


# ---------- rent ----------

def _prop(**kw):
    defaults = dict(user_id=1, address="1 A St", postcode="NW4 3AB", rent_amount_gbp=1000, rent_frequency="monthly",
                    tenancy_start=date(2026, 1, 31))
    p = Property(**{**defaults, **kw})
    p.rent_payments = []
    p.repairs = []
    return p


def test_due_dates_keep_month_ends_and_weeks():
    p = _prop()
    assert due_dates(p, date(2026, 4, 30)) == [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31),
                                                date(2026, 4, 30)]
    w = _prop(rent_frequency="weekly", tenancy_start=date(2026, 1, 1))
    assert len(due_dates(w, date(2026, 1, 29))) == 5


def test_arrears_levels():
    p = _prop()
    today = date(2026, 4, 30)  # 4 payments due = 4000
    p.rent_payments = [RentPayment(property_id=1, paid_on=date(2026, 1, 31), amount_gbp=1000)]
    pos = position(p, today)
    assert pos.arrears == 3000 and pos.oldest_unpaid == date(2026, 2, 28)
    assert alert_level(p, today) == 1
    p.rent_payments.append(RentPayment(property_id=1, paid_on=date(2026, 4, 1), amount_gbp=2500))
    assert alert_level(p, today) == 0 and position(p, today).arrears == 500
    p.rent_payments.append(RentPayment(property_id=1, paid_on=date(2026, 4, 2), amount_gbp=500))
    assert position(p, today).arrears == 0


def test_rent_page_records_payment_and_tax_record(client):
    pid = add_property(client)
    let(client, pid, date.today() - timedelta(days=65))
    page = client.get(f"/properties/{pid}/rent").text
    assert "owed" in page
    r = client.post(f"/properties/{pid}/rent/payments", data={"paid_on": date.today().isoformat(),
                                                               "amount_gbp": "1650", "method": "bank_transfer"},
                    follow_redirects=False)
    assert r.status_code == 303
    with db() as s:
        assert s.exec(select(RentPayment)).one().amount_gbp == 1650
        assert not s.exec(select(Transaction)).all()  # tax records are retired
    assert "Rent" in client.get("/plan").text
    bad = client.post(f"/properties/{pid}/rent/payments", data={"paid_on": (date.today() + timedelta(days=5)).isoformat(),
                                                                 "amount_gbp": "10"})
    assert bad.status_code == 400 and "future" in bad.text
    nan = client.post(f"/properties/{pid}/rent/payments", data={"paid_on": date.today().isoformat(), "amount_gbp": "nan"})
    assert nan.status_code == 400
    csv_text = client.get(f"/properties/{pid}/rent.csv").text
    assert "Payment received" in csv_text and "Rent due" in csv_text
    with db() as s:
        payment_id = s.exec(select(RentPayment)).one().id
    client.post(f"/rent-payments/{payment_id}/delete")
    with db() as s:
        assert not s.exec(select(RentPayment)).all()


def test_rent_alert_emails_once_per_level(client, monkeypatch):
    from app import reminders

    pid = add_property(client)
    let(client, pid, date.today() - timedelta(days=100))  # 4 payments due, nothing paid
    sent = []
    monkeypatch.setattr(reminders, "send", sent.append)
    with db() as s:
        assert reminders.send_rent_alerts(s, date.today(), "https://x.example") == 1
        assert reminders.send_rent_alerts(s, date.today(), "https://x.example") == 0
    assert "Rent is overdue" in sent[0]["Subject"] and f"/properties/{pid}/rent" in sent[0].get_content()
    assert "ground 8" not in sent[0].get_content().lower()


def test_other_landlords_cannot_touch_rent(app_module, client):
    pid = add_property(client)
    other = new_client(app_module, "other@example.com")
    assert other.get(f"/properties/{pid}/rent").status_code == 404
    assert other.post(f"/properties/{pid}/rent/payments", data={"paid_on": "2026-01-01", "amount_gbp": "1"}).status_code == 404


# ---------- repairs ----------

def test_working_days_skip_weekends_and_bank_holidays():
    assert add_working_days(date(2026, 11, 27), 1) == date(2026, 11, 30)  # Friday -> Monday
    assert add_working_days(date(2026, 12, 23), 3) == date(2026, 12, 30)  # Christmas and the 28th skipped
    r = RepairRequest(property_id=1, reported_on=date(2026, 11, 2), category="damp_mould", title="Mould")
    assert next_step(r) == ("Investigate", date(2026, 11, 16))
    r.investigated_on = date(2026, 11, 10)
    assert next_step(r) == ("Send the tenant a written summary", date(2026, 11, 13))
    r.summary_sent_on = date(2026, 11, 11)
    assert next_step(r) == ("Make safe", date(2026, 11, 17))
    e = RepairRequest(property_id=1, reported_on=date(2026, 11, 2), category="emergency", title="Gas")
    assert next_step(e)[1] == date(2026, 11, 3)


def test_repair_log_flow_feeds_plan_and_evidence(client):
    pid = add_property(client)
    old = (date.today() - timedelta(days=40)).isoformat()
    r = client.post(f"/properties/{pid}/repairs", data={"reported_on": old, "category": "routine",
                                                         "title": "Dripping tap"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Repair: Dripping tap" in client.get("/plan").text
    with db() as s:
        repair = s.exec(select(RepairRequest)).one()
        assert s.exec(select(EvidenceEntry)).one().title == "Repair reported: Dripping tap"
    client.post(f"/repairs/{repair.id}/step", data={"step": "completed_on", "on": date.today().isoformat()})
    assert "Repair: Dripping tap" not in client.get("/plan").text
    again = client.post(f"/repairs/{repair.id}/step", data={"step": "completed_on", "on": date.today().isoformat()})
    assert again.status_code == 400 and "be changed once saved" in again.text
    assert client.post(f"/properties/{pid}/repairs", data={"reported_on": old, "category": "made-up",
                                                            "title": "x"}).status_code == 400


# ---------- inventories ----------

def test_inventory_photos_lock_and_compare(client):
    pid = add_property(client)
    r = client.post(f"/properties/{pid}/inventories", data={"kind": "check_in", "conducted_on": "2026-01-10",
                                                             "tenant_names": "Sam"}, follow_redirects=False)
    inv_url = r.headers["location"]
    photo = png_bytes()
    client.post(f"{inv_url}/items", data={"room": "Kitchen", "item": "Oven", "condition": "good"},
                files={"photo": ("oven.png", photo, "image/png")})
    client.post(f"{inv_url}/items", data={"room": "Kitchen", "item": "Floor", "condition": "good"})
    bad = client.post(f"{inv_url}/items", data={"room": "Kitchen", "item": "X", "condition": "good"},
                      files={"photo": ("x.png", b"not an image", "image/png")})
    assert bad.status_code == 400
    page = client.get(inv_url).text
    assert "Oven" in page and hashlib.sha256(photo).hexdigest()[:12] in page
    assert client.post(f"{inv_url}/lock", follow_redirects=False).status_code == 303
    locked = client.post(f"{inv_url}/items", data={"room": "Hall", "item": "Door", "condition": "good"})
    assert locked.status_code == 400 and "signed off" in locked.text
    assert client.get(f"{inv_url}/pdf").content.startswith(b"%PDF")

    r = client.post(f"/properties/{pid}/inventories", data={"kind": "check_out", "conducted_on": "2026-06-10",
                                                             "copy_from_check_in": "true"}, follow_redirects=False)
    out_url = r.headers["location"]
    with db() as s:
        from app.models import InventoryItem
        items = s.exec(select(InventoryItem).where(InventoryItem.inventory_id == int(out_url.rsplit("/", 1)[1]))).all()
        oven = next(i for i in items if i.item == "Oven")
    assert len(items) == 2
    client.post(f"/inventory-items/{oven.id}/update", data={"condition": "damaged", "notes": "Burnt door"})
    page = client.get(out_url).text
    assert "1 item in worse condition" in page and "Burnt door" in page


# ---------- send to tenant ----------

def test_send_certificate_to_tenants(client, gas_pdf, monkeypatch):
    from app import features

    pid = add_property(client)
    r = client.post(f"/properties/{pid}/certificates", files={"file": ("gas.pdf", gas_pdf, "application/pdf")},
                    follow_redirects=False)
    cert_id = r.headers["location"].split("/")[2]
    client.post(f"/certificates/{cert_id}/approve", data={"cert_type": "gas_safety", "issue_date": "2026-01-15",
                                                           "expiry_date": "2027-01-14"})
    no_emails = client.post(f"/certificates/{cert_id}/send", follow_redirects=False)
    assert no_emails.headers["location"].endswith("/tenancy#tenants")
    assert client.post(f"/properties/{pid}/tenants", data={"tenant_emails": "not-an-email"}).status_code == 400
    client.post(f"/properties/{pid}/tenants", data={"tenant_emails": "Sam@Example.com; alex@example.com"})
    sent = []
    monkeypatch.setattr(features, "send", sent.append)
    r = client.post(f"/certificates/{cert_id}/send", follow_redirects=False)
    assert r.status_code == 303
    msg = sent[0]
    assert msg["To"] == "sam@example.com, alex@example.com" and msg["Reply-To"] == "jil@example.com"
    attachment = next(msg.iter_attachments())
    assert attachment.get_content() == gas_pdf
    with db() as s:
        cert = s.get(Certificate, int(cert_id))
        assert cert.given_to_tenants_on == date.today()
        entry = s.exec(select(EvidenceEntry)).one()
        assert entry.file_sha256 == hashlib.sha256(gas_pdf).hexdigest() and "sam@example.com" in entry.notes


# ---------- certificate-first set-up ----------

def test_find_address_on_certificates():
    text = "Gas Safety Record\nProperty address: 14 Elm Road, London NW4 3AB\nEngineer: Acme Gas, Leeds LS1 4AP"
    assert find_address(text) == "14 Elm Road, London NW4 3AB"
    assert split_address("14 Elm Road, London NW4 3AB") == ("14 Elm Road, London", "NW4 3AB")


def test_start_from_certificate(client, gas_pdf):
    r = client.post("/start/certificate", files={"file": ("gas.pdf", gas_pdf, "application/pdf")})
    assert r.status_code == 200 and 'value="14 Elm Road, London"' in r.text and 'value="NW4 3AB"' in r.text
    r = client.post("/start/confirm", data={"address": "14 Elm Road, London", "postcode": "NW4 3AB", "bedrooms": 2,
                                            "occupants": 2, "rent_amount_gbp": 1500, "rent_frequency": "monthly",
                                            "has_gas": "true"}, follow_redirects=False)
    assert r.status_code == 303 and "/review" in r.headers["location"]
    with db() as s:
        cert = s.exec(select(Certificate)).one()
        assert cert.cert_type == "gas_safety" and cert.expiry_date == date(2027, 1, 14) and not cert.approved
    again = client.post("/start/confirm", data={"address": "x", "postcode": "NW4 3AB"}, follow_redirects=False)
    assert again.headers["location"] == "/start"  # the staged upload can't be used twice


# ---------- billing ----------

def _signed(payload: bytes, secret: str) -> str:
    t = int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


@pytest.fixture
def stripe_env(monkeypatch):
    for k, v in {"STRIPE_SECRET_KEY": "sk_test", "STRIPE_WEBHOOK_SECRET": "whsec_test",
                 "STRIPE_PRICE_MONTHLY": "price_m", "STRIPE_PRICE_YEARLY": "price_y"}.items():
        monkeypatch.setenv(k, v)
    calls = []

    def fake_http(method, path, data=None):
        calls.append((method, path, data))
        if path == "/checkout/sessions":
            return {"url": "https://checkout.stripe.test/s/1"}
        return {"current_period_end": int(time.time()) + 20 * 86400}

    monkeypatch.setattr(billing, "_http", fake_http)
    return calls


def test_billing_off_until_configured(client):
    page = client.get("/billing").text
    assert "Payments aren't switched on yet" in page
    assert client.post("/billing/checkout", data={"interval": "month"}).status_code == 400


def test_billing_checkout_webhook_and_cooling_off_cancel(client, stripe_env):
    page = client.get("/billing").text
    assert "Key information" in page and "14 days" in page
    r = client.post("/billing/checkout", data={"interval": "month"}, follow_redirects=False)
    assert r.headers["location"] == "https://checkout.stripe.test/s/1"
    with db() as s:
        uid = s.exec(select(User)).one().id
    payload = json.dumps({"type": "checkout.session.completed", "data": {"object": {
        "client_reference_id": str(uid), "customer": "cus_1", "subscription": "sub_1",
        "metadata": {"interval": "month"}}}}).encode()
    assert anon_post(client, payload, "bad").status_code == 400
    assert anon_post(client, payload, _signed(payload, "whsec_test")).status_code == 200
    paid = json.dumps({"type": "invoice.paid", "data": {"object": {
        "customer": "cus_1", "payment_intent": "pi_1", "amount_paid": 900, "created": int(time.time()),
        "billing_reason": "subscription_create"}}}).encode()
    anon_post(client, paid, _signed(paid, "whsec_test"))
    with db() as s:
        user = s.get(User, uid)
        assert user.plan_status == "active" and user.cooling_off_ends == date.today() + timedelta(days=14)
    r = client.post("/billing/cancel", follow_redirects=False)
    assert r.status_code == 303
    assert ("DELETE", "/subscriptions/sub_1", None) in stripe_env
    refund = next(c for c in stripe_env if c[1] == "/refunds")
    assert refund[2] == {"payment_intent": "pi_1", "amount": "900"}  # same day: nothing used yet
    with db() as s:
        assert s.get(User, uid).plan_status == "cancelled"
        kinds = [e.kind for e in s.exec(select(SubscriptionEvent)).all()]
        assert {"subscribed", "refunded", "cancel_requested"} <= set(kinds)


def anon_post(client, payload, signature):
    return client.post("/billing/webhook", content=payload, headers={"stripe-signature": signature,
                                                                     "content-type": "application/json"})


def test_cancel_after_cooling_off_ends_at_period_end(stripe_env):
    user = User(id=1, email="a@b.c", password_hash="x", plan_status="active", plan_interval="month",
                stripe_subscription_id="sub_1", cooling_off_ends=date.today() - timedelta(days=1))

    class S:
        def add(self, _): pass
        def commit(self): pass

    message = billing.cancel(S(), user)
    assert user.plan_status == "cancelling" and "keep access" in message
    assert stripe_env[-1] == ("POST", "/subscriptions/sub_1", {"cancel_at_period_end": "true"})


def test_renewal_reminders_follow_the_rules():
    today = date(2027, 6, 1)
    yearly = User(email="y@x.y", password_hash="x", plan_status="active", plan_interval="year",
                  renews_on=today + timedelta(days=30))
    assert billing.reminder_due(yearly, today)
    yearly.last_reminder_on = today
    assert not billing.reminder_due(yearly, today + timedelta(days=10))
    assert billing.reminder_due(yearly, today + timedelta(days=23))  # 7 days before
    monthly = User(email="m@x.y", password_hash="x", plan_status="active", plan_interval="month",
                   subscribed_on=date(2027, 1, 1), renews_on=date(2027, 7, 1))
    assert billing.reminder_due(monthly, date(2027, 6, 26))
    assert not billing.reminder_due(monthly, date(2027, 6, 20))
    monthly.renews_on = date(2027, 3, 1)
    assert not billing.reminder_due(monthly, date(2027, 2, 26))  # fewer than 6 months since sign-up


def test_signature_check_rejects_old_or_forged():
    payload = b"{}"
    assert billing.verify_signature(payload, _signed(payload, "s"), "s")
    assert not billing.verify_signature(payload, _signed(payload, "other"), "s")
    old = int(time.time()) - 3600
    sig = hmac.new(b"s", f"{old}.".encode() + payload, hashlib.sha256).hexdigest()
    assert not billing.verify_signature(payload, f"t={old},v1={sig}", "s")


# ---------- retired features ----------

def test_retired_features_are_gone(client):
    pid = add_property(client)
    for url in (f"/properties/{pid}/possession", f"/properties/{pid}/possession-file.zip", "/money",
                "/money/records.csv", "/money/quarterly-2026.csv"):
        assert client.get(url).status_code == 404, url
    page = client.get(f"/properties/{pid}").text + client.get("/").text
    assert "Eviction readiness" not in page and "Tax records" not in page


# ---------- account data ----------

def test_export_and_delete_cover_new_records(client):
    pid = add_property(client)
    let(client, pid, date.today() - timedelta(days=10))
    client.post(f"/properties/{pid}/rent/payments", data={"paid_on": date.today().isoformat(), "amount_gbp": "100"})
    client.post(f"/properties/{pid}/repairs", data={"reported_on": date.today().isoformat(), "category": "routine",
                                                     "title": "Tap"})
    data = json.loads(zipfile.ZipFile(io.BytesIO(client.get("/settings/export.zip").content))
                      .read("keyset-data.json"))
    assert data["properties"][0]["rent_payments"] and data["properties"][0]["repairs"]
    assert client.post(f"/properties/{pid}/delete").status_code == 400  # records must be kept
    from tests.test_app import PASSWORD
    client.post("/settings/delete-account", data={"password": PASSWORD})
    with db() as s:
        for model in (User, Property, RentPayment, RepairRequest, Transaction, EvidenceEntry):
            assert not s.exec(select(model)).all(), model
