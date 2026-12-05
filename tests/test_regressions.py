"""One or more tests per bug found in the November 2026 review."""

import base64
import importlib
import inspect
import json
import sqlite3
from datetime import date, timedelta

import itsdangerous
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine, select

import app.compliance as compliance
from app.extract import extract, extract_from_text, parse_ai_json
from app.models import Certificate, Property, User
from app.reminders import run
from app.rules import CertType, Status, check_certificate
from tests.conftest import make_pdf
from tests.test_app import add_property, app_module, client, new_client  # noqa: F401  (fixtures)

TODAY = date(2026, 11, 24)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def upload(client, pid, data=None, name="x.pdf", media="application/pdf"):
    return client.post(f"/properties/{pid}/certificates",
                       files={"file": (name, data if data is not None else make_pdf(["Scan"]), media)},
                       follow_redirects=False)


def upload_id(client, pid, **kw):
    return upload(client, pid, **kw).headers["location"].split("/")[2]


def status_of(client, pid, cert_type):
    pack = client.get(f"/api/properties/{pid}/pack").json()
    return next(c["status"] for c in pack["certificates"] if c["type"] == cert_type)


# ---------- login cookie key ----------

def test_cookie_signed_with_old_public_default_key_is_rejected(app_module):
    new_client(app_module)
    payload = base64.b64encode(json.dumps({"user_id": 1}).encode())
    cookie = itsdangerous.TimestampSigner("dev-only-change-me").sign(payload).decode()
    with TestClient(app_module.app) as attacker:
        attacker.cookies.set("lo_session", cookie)
        assert attacker.get("/settings", follow_redirects=False).status_code == 303


@pytest.mark.parametrize("weak", ["dev-only-change-me", "short", "changeme"])
def test_weak_secret_key_stops_startup(weak, monkeypatch):
    from app.config import session_secret
    monkeypatch.setenv("SECRET_KEY", weak)
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        session_secret()


def test_strong_secret_key_is_used(monkeypatch):
    from app.config import session_secret
    monkeypatch.setenv("SECRET_KEY", "k" * 48)
    assert session_secret() == "k" * 48


def test_missing_secret_key_uses_a_fresh_random_one(monkeypatch):
    from app.config import session_secret
    monkeypatch.setenv("SECRET_KEY", "")
    assert session_secret() != session_secret()


# ---------- which certificates count as valid ----------

def test_unsatisfactory_eicr_fails():
    r = check_certificate(CertType.EICR, date(2026, 10, 1), None, outcome="unsatisfactory", today=TODAY)
    assert r.status is Status.FAILS_STANDARD


def test_eicr_without_a_result_is_not_valid():
    assert check_certificate(CertType.EICR, date(2026, 10, 1), None, today=TODAY).status is Status.NEEDS_DETAILS


@pytest.mark.parametrize("outcome", ["satisfactory", "remedied"])
def test_satisfactory_or_remedied_eicr_is_valid(outcome):
    assert check_certificate(CertType.EICR, date(2026, 10, 1), None, outcome=outcome, today=TODAY).status is Status.OK


def test_expired_eicr_without_a_result_is_still_expired():
    assert check_certificate(CertType.EICR, date(2015, 1, 1), None, today=TODAY).status is Status.EXPIRED


@pytest.mark.parametrize("rating", [None, "", "Z"])
def test_epc_without_a_real_rating_is_not_valid(rating):
    r = check_certificate(CertType.EPC, date(2024, 1, 1), None, rating, today=TODAY)
    assert r.status is Status.NEEDS_DETAILS


def gas_property(*certs):
    p = Property(id=1, user_id=1, address="a", postcode="b", has_gas=True)
    p.certificates = [Certificate(cert_type="gas_safety", approved=True, **c) for c in certs]
    return p


def test_renewal_with_only_an_issue_date_replaces_the_old_certificate():
    p = gas_property({"issue_date": date(2025, 9, 1), "expiry_date": date(2026, 9, 1)},
                     {"issue_date": date(2026, 8, 20)})
    assert compliance.property_checks(p, today=TODAY)[0].status is Status.OK


def test_renewal_with_only_an_expiry_date_replaces_the_old_certificate():
    p = gas_property({"issue_date": date(2025, 9, 1), "expiry_date": date(2026, 9, 1)},
                     {"expiry_date": date(2027, 8, 20)})
    assert compliance.latest_certificate(p, CertType.GAS_SAFETY).expiry_date == date(2027, 8, 20)


def test_newer_failed_report_beats_older_pass_with_later_expiry(client):
    pid = add_property(client, has_gas=False)
    for issued, expiry, outcome in (("2023-01-10", "2028-01-09", "satisfactory"),
                                    ("2026-10-01", "2026-12-31", "unsatisfactory")):
        client.post(f"/certificates/{upload_id(client, pid)}/approve",
                    data={"cert_type": "eicr", "issue_date": issued, "expiry_date": expiry, "outcome": outcome})
    assert status_of(client, pid, "eicr") == "fails_standard"


# ---------- reading certificates ----------

@pytest.mark.parametrize("line,expected", [
    ("Overall assessment: UNSATISFACTORY", "unsatisfactory"),
    ("Overall assessment: SATISFACTORY", "satisfactory"),
    ("Overall assessment: Not satisfactory", "unsatisfactory"),
    ("Overall assessment: SATISFACTORY / UNSATISFACTORY", None),
    ("The wiring looked fine", None),
])
def test_reads_eicr_result(line, expected):
    assert extract_from_text(f"Electrical Installation Condition Report\n{line}").outcome == expected


@pytest.mark.parametrize("given,expected", [("unsatisfactory", "unsatisfactory"), ("Satisfactory", "satisfactory"),
                                            ("maybe", None), (None, None)])
def test_reads_ai_eicr_result(given, expected):
    assert parse_ai_json(json.dumps({"cert_type": "eicr", "outcome": given})).outcome == expected


@pytest.mark.parametrize("text,expected", [
    ("Energy Performance Certificate\nAddress: 1 High St", None),
    ("This certificate confirms the work\nCertificate number: GSR-2026-88412", "GSR-2026-88412"),
    ("Report reference: EICR-77", "EICR-77"),
    ("Certificate No. 0310-2846-7390", "0310-2846-7390"),
    ("Phone number: 02079460000", None),
])
def test_reference_number_is_not_an_ordinary_word(text, expected):
    assert extract_from_text(text).reference == expected


def test_unreadable_pdf_asks_for_manual_entry(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert "by hand" in extract(b"%PDF-1.4 broken", "application/pdf").notes


# ---------- uploads ----------

def test_file_that_is_not_really_a_pdf_is_refused_and_not_stored(client, app_module):
    pid = add_property(client)
    r = upload(client, pid, b"not a pdf")
    assert r.status_code == 400 and "PDF, JPG, PNG or WEBP" in r.text
    assert list(app_module.UPLOAD_DIR.iterdir()) == []


def test_damaged_pdf_can_still_be_entered_by_hand(client):
    pid = add_property(client)
    r = upload(client, pid, b"%PDF-1.4 broken")
    assert r.status_code == 303
    assert "by hand" in client.get(r.headers["location"]).text


def test_stored_extension_comes_from_the_content(client, app_module):
    upload(client, add_property(client), PNG, name="evil.html", media="image/png")
    assert [p.suffix for p in app_module.UPLOAD_DIR.iterdir()] == [".png"]


def test_failed_save_leaves_no_stray_file(client, app_module, monkeypatch):
    pid = add_property(client)

    def fail(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(app_module, "Certificate", fail)
    with pytest.raises(RuntimeError):
        upload(client, pid)
    assert list(app_module.UPLOAD_DIR.iterdir()) == []


def test_reading_a_certificate_does_not_block_other_requests(app_module):
    # FastAPI runs plain (non-async) routes in a worker thread, so slow AI calls don't stall the server.
    assert not inspect.iscoroutinefunction(app_module.upload_certificate)


# ---------- seeing the uploaded file ----------

def test_review_page_shows_the_uploaded_file(client):
    data = make_pdf(["Scan"])
    cert_id = upload_id(client, add_property(client), data=data)
    cert_id = cert_id.split("?")[0]
    assert f"/certificates/{cert_id}/file" in client.get(f"/certificates/{cert_id}/review").text
    r = client.get(f"/certificates/{cert_id}/file")
    assert r.content == data and r.headers["content-type"] == "application/pdf"
    assert r.headers["x-content-type-options"] == "nosniff" and "no-store" in r.headers["cache-control"]


def test_uploaded_file_is_private(client, app_module):
    cert_id = upload_id(client, add_property(client))
    assert client.get(f"/certificates/{cert_id}/file").status_code == 200
    bob = new_client(app_module, "bob@example.com")
    assert bob.get(f"/certificates/{cert_id}/file").status_code == 404
    with TestClient(app_module.app) as anon:
        assert anon.get(f"/certificates/{cert_id}/file", follow_redirects=False).status_code == 303


def test_approved_certificate_can_be_opened_and_corrected(client):
    pid = add_property(client)
    cert_id = upload_id(client, pid)
    client.post(f"/certificates/{cert_id}/approve", data={"cert_type": "gas_safety", "issue_date": "2026-06-01"})
    page = client.get(f"/properties/{pid}").text
    assert f"/certificates/{cert_id}/file" in page and f"/certificates/{cert_id}/review" in page


# ---------- approval ----------

@pytest.mark.parametrize("fields,message", [
    ({"cert_type": "gas_safety", "issue_date": "banana"}, "valid date"),
    ({"cert_type": "gas_safety"}, "issue date or an expiry date"),
    ({"cert_type": "gas_safety", "issue_date": "2026-06-01", "expiry_date": "2025-06-01"}, "before the issue date"),
    ({"cert_type": "gas_safety", "issue_date": "2999-01-01"}, "in the future"),
    ({"cert_type": "gas_safety", "issue_date": "9999-12-31"}, "in the future"),
    ({"cert_type": "gas_safety", "expiry_date": "0001-01-01"}, "valid date"),
    ({"cert_type": "gas_safety", "expiry_date": "9999-12-31"}, "valid date"),
    ({"cert_type": "epc", "issue_date": "2024-01-01"}, "EPC rating"),
    ({"cert_type": "epc", "issue_date": "2024-01-01", "epc_rating": "Z"}, "EPC rating"),
    ({"cert_type": "eicr", "issue_date": "2025-06-01"}, "EICR result"),
])
def test_approval_rejects_bad_details_without_approving(client, fields, message):
    pid = add_property(client)
    cert_id = upload_id(client, pid)
    r = client.post(f"/certificates/{cert_id}/approve", data={**fields, "reference": "KEEP-ME-1"})
    assert r.status_code == 400 and message in r.text and "KEEP-ME-1" in r.text
    assert "Waiting for your approval" in client.get(f"/properties/{pid}").text


# ---------- reminders ----------

@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def landlord(session, email="jil@example.com", expiry=TODAY + timedelta(days=30), address="14 Elm Road"):
    user = User(email=email, password_hash="x", name="Jil")
    session.add(user)
    session.commit()
    prop = Property(user_id=user.id, address=address, postcode="NW4 3AB", has_gas=False)
    session.add(prop)
    session.commit()
    session.add(Certificate(property_id=prop.id, cert_type="eicr", expiry_date=expiry, outcome="satisfactory",
                            approved=True))
    session.commit()
    return user


def test_reminder_is_sent_late_if_the_daily_job_missed_the_day(session, capsys):
    landlord(session)  # its 30-day milestone falls on TODAY
    assert run(session, today=TODAY - timedelta(days=1)) == 0
    assert run(session, today=TODAY + timedelta(days=2)) == 1
    assert "expires in 28 days" in capsys.readouterr().out


def test_missed_expiry_day_reminder_says_expired(session, capsys):
    landlord(session, expiry=TODAY)
    run(session, today=TODAY - timedelta(days=1))
    assert run(session, today=TODAY + timedelta(days=2)) == 1
    out = capsys.readouterr().out
    assert "expired 2 days ago" in out and "expires in -" not in out


def test_running_twice_in_a_day_sends_once(session):
    landlord(session)
    assert [run(session, today=TODAY), run(session, today=TODAY)] == [1, 0]


def test_dry_run_does_not_use_up_the_reminder(session):
    landlord(session)
    assert [run(session, today=TODAY, dry_run=True), run(session, today=TODAY)] == [1, 1]


def test_one_failed_email_does_not_stop_the_rest_and_is_retried(session, monkeypatch):
    import app.reminders
    landlord(session, "broken@example.com")
    landlord(session, "fine@example.com")
    delivered, broken = [], [True]

    def fake_send(msg):
        if msg["To"] == "broken@example.com" and broken[0]:
            raise OSError("mailbox unavailable")
        delivered.append(msg["To"])

    monkeypatch.setattr(app.reminders, "send", fake_send)
    failures = []
    assert run(session, today=TODAY, failures=failures) == 1
    assert delivered == ["fine@example.com"] and len(failures) == 1
    broken[0] = False
    assert run(session, today=TODAY + timedelta(days=1)) == 1
    assert delivered == ["fine@example.com", "broken@example.com"]


def test_line_break_in_address_does_not_break_the_email(session):
    landlord(session, address="14 Elm Road\nLondon")
    assert run(session, today=TODAY) == 1


# ---------- editing and deleting properties ----------

EDITED = {"address": "15 Oak Road", "postcode": "n1 1aa", "bedrooms": 4, "occupants": 5,
          "rent_amount_gbp": 2000, "rent_frequency": "weekly"}


def test_edit_property(client):
    pid = add_property(client)
    assert "14 Elm Road" in client.get(f"/properties/{pid}/edit").text
    assert client.post(f"/properties/{pid}/edit", data=EDITED, follow_redirects=False).status_code == 303
    pack = client.get(f"/api/properties/{pid}/pack").json()
    assert pack["property"]["address"] == "15 Oak Road" and pack["property"]["postcode"] == "N1 1AA"
    assert [c["type"] for c in pack["certificates"]] == ["eicr", "epc"]  # gas box was unticked


def test_delete_property_removes_its_certificates_and_files(client, app_module):
    pid = add_property(client)
    cert_id = upload_id(client, pid)
    assert client.post(f"/properties/{pid}/delete", follow_redirects=False).status_code == 303
    assert client.get(f"/properties/{pid}").status_code == 404
    assert client.get(f"/certificates/{cert_id}/review").status_code == 404
    assert list(app_module.UPLOAD_DIR.iterdir()) == []


def test_property_with_evidence_cannot_be_deleted(client):
    pid = add_property(client)
    client.post(f"/properties/{pid}/evidence", data={"occurred_on": "2026-11-20", "category": "repair", "title": "Tap"})
    r = client.post(f"/properties/{pid}/delete")
    assert r.status_code == 400 and "evidence log" in r.text
    assert client.get(f"/properties/{pid}").status_code == 200


def test_cannot_edit_or_delete_another_landlords_property(client, app_module):
    pid = add_property(client)
    bob = new_client(app_module, "bob@example.com")
    assert bob.get(f"/properties/{pid}/edit").status_code == 404
    assert bob.post(f"/properties/{pid}/edit", data=EDITED).status_code == 404
    assert bob.post(f"/properties/{pid}/delete").status_code == 404
    assert "14 Elm Road" in client.get(f"/properties/{pid}").text
    assert client.get(f"/properties/{pid}/edit").status_code == 200


# ---------- existing databases ----------

def test_older_database_gains_the_new_columns_and_keeps_its_rows(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    import app.db
    importlib.reload(app.db)
    app.db.init_db()
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE certificate DROP COLUMN outcome")
    db.execute('ALTER TABLE "user" DROP COLUMN reminded_through')
    db.execute("""INSERT INTO "user" (email, password_hash, name, calendar_token, reminders_enabled, created_at)
                  VALUES ('old@example.com', 'x', '', 't', 1, '2026-01-01 00:00:00')""")
    db.commit()
    db.close()
    app.db.init_db()
    with Session(app.db.engine) as s:
        assert s.exec(select(User)).one().email == "old@example.com"
        assert s.exec(select(Certificate)).all() == []


# ---------- found in the full check (24 Nov 2026) ----------

def test_reset_link_uses_public_app_url(app_module, monkeypatch):
    """Behind a host's proxy the request URL can be internal, so emails must use APP_URL."""
    sent = []
    monkeypatch.setenv("APP_URL", "https://keyset.example/")
    monkeypatch.setattr(app_module, "send", sent.append)
    c = new_client(app_module)
    c.post("/logout")
    c.post("/forgot", data={"email": "jil@example.com"})
    assert "https://keyset.example/reset/" in sent[0].get_content()


def test_forgot_page_same_when_email_fails(app_module, monkeypatch):
    """A mail error must not crash the page, or it would reveal which emails have accounts."""
    def broken(msg):
        raise OSError("mail server down")
    monkeypatch.setattr(app_module, "send", broken)
    c = new_client(app_module)
    c.post("/logout")
    known = c.post("/forgot", data={"email": "jil@example.com"})
    unknown = c.post("/forgot", data={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 200
    assert known.text == unknown.text


def test_smtp_checks_certificate_and_has_timeout(monkeypatch):
    import app.mailer as mailer
    seen = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            seen.update(host=host, port=port, timeout=timeout)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def starttls(self, context=None):
            seen["context"] = context
        def send_message(self, msg):
            seen["sent"] = True

    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setenv("EMAIL_BACKEND", "smtp")
    monkeypatch.setenv("SMTP_HOST", "mail.example")
    monkeypatch.delenv("SMTP_TLS", raising=False)
    monkeypatch.delenv("SMTP_PORT", raising=False)
    monkeypatch.delenv("SMTP_USER", raising=False)
    mailer.send(mailer.new_message("a@example.com", "s", "b"))
    assert seen["port"] == 587 and seen["timeout"] and seen["sent"]
    assert seen["context"].verify_mode.name == "CERT_REQUIRED"

    monkeypatch.setenv("SMTP_TLS", "plain-text-please")
    with pytest.raises(ValueError):
        mailer.send(mailer.new_message("a@example.com", "s", "b"))
