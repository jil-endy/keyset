import importlib

import pytest
from fastapi.testclient import TestClient

PASSWORD = "correct-horse-battery"


@pytest.fixture
def app_module(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    import app.auth
    import app.db
    import app.main
    importlib.reload(app.db)
    importlib.reload(app.auth)
    importlib.reload(app.main)
    return app.main


def new_client(app_module, email="jil@example.com"):
    c = TestClient(app_module.app)
    c.__enter__()
    r = c.post("/signup", data={"email": email, "password": PASSWORD, "name": "Jil"}, follow_redirects=False)
    assert r.status_code == 303
    return c


@pytest.fixture
def client(app_module):
    c = new_client(app_module)
    yield c
    c.__exit__(None, None, None)


def add_property(client, has_gas=True, address="14 Elm Road"):
    data = {"address": address, "postcode": "nw4 3ab", "bedrooms": 2, "occupants": 3,
            "rent_amount_gbp": 1650, "rent_frequency": "monthly"}
    if has_gas:
        data["has_gas"] = "true"
    r = client.post("/properties", data=data, follow_redirects=False)
    assert r.status_code == 303
    return int(r.headers["location"].rsplit("/", 1)[-1])


def upload_and_approve(client, pid, **fields):
    r = client.post(f"/properties/{pid}/certificates",
                    files={"file": ("x.pdf", _blank_pdf(), "application/pdf")}, follow_redirects=False)
    cert_id = r.headers["location"].split("/")[2]
    client.post(f"/certificates/{cert_id}/approve", data=fields)
    return cert_id


# ---------- accounts ----------

def test_pages_require_login(app_module):
    with TestClient(app_module.app) as anon:
        for path in ("/settings", "/properties/1", "/calendar.ics", "/admin/stats"):
            r = anon.get(path, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/login"


def test_login_logout_and_wrong_password(app_module):
    c = new_client(app_module)
    c.post("/logout")
    assert c.get("/settings", follow_redirects=False).status_code == 303
    bad = c.post("/login", data={"email": "jil@example.com", "password": "wrong-password"})
    assert bad.status_code == 400 and "incorrect" in bad.text
    ok = c.post("/login", data={"email": "JIL@example.com", "password": PASSWORD}, follow_redirects=False)
    assert ok.status_code == 303
    assert c.get("/").status_code == 200


def test_signup_validation(app_module):
    with TestClient(app_module.app) as c:
        assert c.post("/signup", data={"email": "a@b.com", "password": "short"}).status_code == 400
        c.post("/signup", data={"email": "a@b.com", "password": PASSWORD})
        dup = c.post("/signup", data={"email": "a@b.com", "password": PASSWORD})
        assert dup.status_code == 400 and "already exists" in dup.text


def test_passwords_are_hashed(app_module):
    from app.auth import verify_password
    from app.models import User
    from sqlmodel import Session, select

    new_client(app_module, "hash@example.com")
    import app.db
    with Session(app.db.engine) as s:
        user = s.exec(select(User).where(User.email == "hash@example.com")).one()
    assert PASSWORD not in user.password_hash
    assert verify_password(PASSWORD, user.password_hash)


def test_landlords_cannot_see_each_others_data(app_module):
    alice = new_client(app_module, "alice@example.com")
    pid = add_property(alice, address="1 Alice Street")
    cert_id = upload_and_approve(alice, pid, cert_type="eicr", issue_date="2025-06-01", outcome="satisfactory")

    bob = new_client(app_module, "bob@example.com")
    assert "1 Alice Street" not in bob.get("/").text
    assert bob.get(f"/properties/{pid}").status_code == 404
    assert bob.get(f"/api/properties/{pid}/pack").status_code == 404
    assert bob.get(f"/certificates/{cert_id}/review").status_code == 404
    assert bob.post(f"/certificates/{cert_id}/approve", data={"cert_type": "epc"}).status_code == 404
    r = bob.post(f"/properties/{pid}/certificates", files={"file": ("x.pdf", _blank_pdf(), "application/pdf")})
    assert r.status_code == 404


# ---------- core flow ----------

def test_full_flow_upload_review_approve_pack(client, gas_pdf):
    pid = add_property(client)
    assert "14 Elm Road" in client.get("/").text

    r = client.post(f"/properties/{pid}/certificates",
                    files={"file": ("cp12.pdf", gas_pdf, "application/pdf")}, follow_redirects=False)
    assert r.status_code == 303
    review_url = r.headers["location"]
    page = client.get(review_url).text
    assert "2026-01-15" in page and "2027-01-14" in page

    cert_id = review_url.split("/")[2]
    pack = client.get(f"/api/properties/{pid}/pack").json()
    assert pack["certificates"][0]["status"] == "missing"  # unapproved does not count

    client.post(f"/certificates/{cert_id}/approve", data={
        "cert_type": "gas_safety", "issue_date": "2026-01-15", "expiry_date": "2027-01-14",
        "reference": "GSR-2026-88412"})
    pack = client.get(f"/api/properties/{pid}/pack").json()
    gas = pack["certificates"][0]
    assert gas["type"] == "gas_safety" and gas["expiry"] == "2027-01-14"
    assert gas["reference"] == "GSR-2026-88412"
    assert pack["property"]["postcode"] == "NW4 3AB"
    assert pack["ready_to_register"] is False
    assert pack["annual_fee_gbp"] == 65


def test_ready_when_all_certs_valid(client):
    pid = add_property(client, has_gas=False)
    upload_and_approve(client, pid, cert_type="eicr", issue_date="2025-06-01", outcome="satisfactory")
    upload_and_approve(client, pid, cert_type="epc", issue_date="2024-01-01", epc_rating="C")
    assert client.get(f"/api/properties/{pid}/pack").json()["ready_to_register"] is True
    assert "Ready to register" in client.get(f"/properties/{pid}/pack").text


def test_calendar_download_and_private_feed(client, app_module):
    pid = add_property(client, has_gas=False)
    upload_and_approve(client, pid, cert_type="eicr", issue_date="2025-06-01", outcome="satisfactory")
    ics = client.get("/calendar.ics").text
    assert "DTSTART;VALUE=DATE:20300601" in ics

    settings = client.get("/settings").text
    import re
    feed_path = re.search(r'(/calendar/[\w\-]+\.ics)', settings).group(1)
    with TestClient(app_module.app) as anon:  # calendar apps have no login cookie
        assert "20300601" in anon.get(feed_path).text
        assert anon.get("/calendar/not-a-real-token.ics").status_code == 404


def test_rejects_unsupported_file(client):
    pid = add_property(client)
    r = client.post(f"/properties/{pid}/certificates", files={"file": ("a.exe", b"MZ", "application/octet-stream")})
    assert r.status_code == 400


def test_toggle_reminders(client):
    client.post("/settings/reminders", data={})
    assert "checked" not in client.get("/settings").text.split("Email me")[0].split("<input")[-1]


def _blank_pdf():
    from tests.conftest import make_pdf
    return make_pdf(["Scanned document"])


# ---------- password reset and lockout ----------

def _reset_link_from(output: str) -> str:
    import re
    return re.search(r"(/reset/[\w\-]+)", output).group(1)


def test_password_reset_flow(app_module, capsys):
    c = new_client(app_module, "reset@example.com")
    c.post("/logout")
    r = c.post("/forgot", data={"email": "reset@example.com"})
    assert "If an account exists" in r.text
    link = _reset_link_from(capsys.readouterr().out)

    assert c.post(link, data={"password": "short"}).status_code == 400
    r = c.post(link, data={"password": "brand-new-password"}, follow_redirects=False)
    assert r.status_code == 303
    c.post("/logout")

    # Old password no longer works, new one does, and the link is single-use.
    assert c.post("/login", data={"email": "reset@example.com", "password": PASSWORD}).status_code == 400
    assert c.post("/login", data={"email": "reset@example.com", "password": "brand-new-password"},
                  follow_redirects=False).status_code == 303
    assert "expired or has already been used" in c.get(link).text


def test_forgot_does_not_reveal_accounts(app_module, capsys):
    with TestClient(app_module.app) as c:
        r = c.post("/forgot", data={"email": "nobody@example.com"})
        assert "If an account exists" in r.text
        assert "/reset/" not in capsys.readouterr().out


def test_expired_reset_link_rejected(app_module, capsys):
    from datetime import datetime, timedelta, timezone

    import app.db
    from app.models import PasswordResetToken
    from sqlmodel import Session, select

    c = new_client(app_module, "late@example.com")
    c.post("/forgot", data={"email": "late@example.com"})
    link = _reset_link_from(capsys.readouterr().out)
    with Session(app.db.engine) as s:
        token = s.exec(select(PasswordResetToken)).one()
        token.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        s.add(token)
        s.commit()
    assert c.post(link, data={"password": "brand-new-password"}).status_code == 400


def test_lockout_after_repeated_failures(app_module):
    c = new_client(app_module, "lock@example.com")
    c.post("/logout")
    for _ in range(5):
        assert c.post("/login", data={"email": "lock@example.com", "password": "wrong-password"}).status_code == 400
    blocked = c.post("/login", data={"email": "lock@example.com", "password": PASSWORD})
    assert blocked.status_code == 429 and "Too many failed attempts" in blocked.text


# ---------- evidence vault ----------

def test_evidence_log_add_list_download_and_csv(client):
    import hashlib
    pid = add_property(client)
    data = b"Hi, the boiler stopped heating water this morning."
    r = client.post(f"/properties/{pid}/evidence", data={
        "occurred_on": "2026-11-20", "category": "tenant_message",
        "title": "Tenant reported no hot water", "notes": "Booked engineer for 21 Nov"},
        files={"file": ("message.txt", data, "text/plain")}, follow_redirects=False)
    assert r.status_code == 303
    client.post(f"/properties/{pid}/evidence", data={
        "occurred_on": "2026-11-21", "category": "repair", "title": "Engineer replaced diverter valve"})

    page = client.get(f"/properties/{pid}/evidence").text
    assert page.index("diverter valve") < page.index("no hot water")  # newest first
    sha = hashlib.sha256(data).hexdigest()
    assert sha[:12] in page

    import re
    file_url = re.search(r'href="(/evidence/\d+/file)"', page).group(1)
    assert client.get(file_url).content == data

    csv_text = client.get(f"/properties/{pid}/evidence.csv").text
    assert csv_text.splitlines()[0].startswith("Date,Category,Title")
    assert "Tenant message" in csv_text and sha in csv_text


def test_evidence_validation(client):
    pid = add_property(client)
    base = {"occurred_on": "2026-11-20", "category": "repair", "title": "Fixed tap"}
    assert client.post(f"/properties/{pid}/evidence", data={**base, "category": "nonsense"}).status_code == 400
    assert client.post(f"/properties/{pid}/evidence", data={**base, "occurred_on": "2999-01-01"}).status_code == 400
    assert client.post(f"/properties/{pid}/evidence", data={**base, "title": "  "}).status_code == 400
    bad = client.post(f"/properties/{pid}/evidence", data=base, files={"file": ("x.exe", b"MZ", "application/octet-stream")})
    assert bad.status_code == 400


def test_evidence_is_private(app_module):
    alice = new_client(app_module, "alice2@example.com")
    pid = add_property(alice)
    alice.post(f"/properties/{pid}/evidence", data={"occurred_on": "2026-11-20", "category": "repair",
                                                    "title": "Private"},
               files={"file": ("a.txt", b"secret", "text/plain")})
    import re
    file_url = re.search(r'href="(/evidence/\d+/file)"', alice.get(f"/properties/{pid}/evidence").text).group(1)

    bob = new_client(app_module, "bob2@example.com")
    assert bob.get(f"/properties/{pid}/evidence").status_code == 404
    assert bob.get(file_url).status_code == 404
    assert bob.get(f"/properties/{pid}/evidence.csv").status_code == 404
    assert bob.post(f"/properties/{pid}/evidence", data={"occurred_on": "2026-11-20", "category": "repair",
                                                         "title": "x"}).status_code == 404


# ---------- landing page and price test ----------

def test_landing_shows_one_price_per_visitor_and_counts_once(app_module):
    import re

    import app.db
    from app.models import LandingVisit
    from sqlmodel import Session, select

    with TestClient(app_module.app) as visitor:
        first = visitor.get("/").text
        assert "Join the founding list" in first
        price = re.search(r"&pound;(\d+)<small>", first).group(1)
        assert price in {"9", "15"}
        for _ in range(3):  # same visitor keeps the same price and is counted once
            assert f"&pound;{price}<small>" in visitor.get("/").text
    with Session(app.db.engine) as s:
        assert len(s.exec(select(LandingVisit)).all()) == 1


def test_waitlist_signup_records_price_seen(app_module):
    import app.db
    from app.models import WaitlistSignup
    from sqlmodel import Session, select

    with TestClient(app_module.app) as visitor:
        visitor.get("/")
        r = visitor.post("/waitlist", data={"email": "Landlord@Example.com", "properties_count": "2"})
        assert "founding list" in r.text
        visitor.post("/waitlist", data={"email": "landlord@example.com"})  # duplicate ignored
        assert visitor.post("/waitlist", data={"email": "not-an-email"}).status_code == 400
    with Session(app.db.engine) as s:
        rows = s.exec(select(WaitlistSignup)).all()
    assert len(rows) == 1
    assert rows[0].email == "landlord@example.com" and rows[0].price_gbp in (9, 15)
    assert rows[0].properties_count == 2


def test_admin_stats_only_for_admins(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "jil@example.com")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/admin.db")
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    import app.auth
    import app.db
    import app.main
    importlib.reload(app.db)
    importlib.reload(app.auth)
    importlib.reload(app.main)

    with TestClient(app.main.app) as visitor:
        visitor.get("/")
        visitor.post("/waitlist", data={"email": "lead@example.com"})

    admin = new_client(app.main, "jil@example.com")
    page = admin.get("/admin/stats").text
    assert "lead@example.com" in page and "Revenue per 100 visitors" in page
    assert "Price test" in admin.get("/settings").text  # nav link for admins

    other = new_client(app.main, "someone@example.com")
    assert other.get("/admin/stats").status_code == 404


# ---------- readable errors and confirmations ----------

def test_browser_errors_are_pages_api_errors_are_json(client):
    pid = add_property(client)
    page = client.post(f"/properties/{pid}/evidence", headers={"accept": "text/html"},
                       data={"occurred_on": "2999-01-01", "category": "repair", "title": "x"})
    assert page.status_code == 400 and "text/html" in page.headers["content-type"]
    assert "be in the future" in page.text
    missing = client.get("/properties/999", headers={"accept": "text/html"})
    assert missing.status_code == 404 and "Page not found" in missing.text
    api = client.get("/api/properties/999/pack")
    assert api.status_code == 404 and api.json()["detail"] == "Property not found"


def test_confirmation_shown_once_after_saving(client):
    r = client.post("/properties", data={"address": "3 Oak Lane", "postcode": "N3 1AA", "has_gas": "true"})
    assert "Property added" in r.text
    assert "Property added" not in client.get(r.url.path).text


# ---------- security review, November 2026 ----------

def test_property_address_cannot_inject_script(client):
    import html as _html
    client.post("/properties", data={"address": "x');alert(document.cookie);//", "postcode": "N1 1AA"})
    page = client.get("/properties/1/edit").text
    assert "onsubmit" not in page and "onclick=\"return confirm" not in page
    assert "alert(document.cookie)" not in _html.unescape(" ".join(
        line for line in page.splitlines() if "<script" in line))
    assert "&#39;);alert(document.cookie);//" in page  # shown as text, safely escaped


def test_error_page_back_link_stays_on_site(client):
    outside = client.get("/properties/999", headers={"accept": "text/html", "referer": "https://evil.example/phish"})
    assert "evil.example" not in outside.text
    inside = client.get("/properties/999", headers={"accept": "text/html", "referer": "http://testserver/settings"})
    assert 'href="/settings"' in inside.text
