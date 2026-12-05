"""One test per issue found in the 25 Nov 2026 audit."""

from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.auth import password_problem
from app.models import Certificate, Property, User
from app.rules import Status
from app.tenancy import copies_check
from tests.test_app import PASSWORD, add_property, app_module, client, new_client  # noqa: F401  (fixtures)


def db():
    import app.db
    return Session(app.db.engine)


def anon(app_module):
    c = TestClient(app_module.app)
    c.__enter__()
    return c


def test_deposit_rejects_nan_infinity_and_absurd_amounts(client):
    pid = add_property(client)
    for bad in ("nan", "inf", "-inf", "1e9", "-5"):
        r = client.post(f"/properties/{pid}/tenancy", data={"deposit_amount_gbp": bad})
        assert r.status_code == 400, bad
    with db() as s:
        assert s.get(Property, pid).deposit_amount_gbp is None


def test_property_details_are_validated(client):
    for data in ({"address": "Neg", "postcode": "E1 6AN", "rent_amount_gbp": "-500"},
                 {"address": "Nan", "postcode": "E1 6AN", "rent_amount_gbp": "nan"},
                 {"address": "Big", "postcode": "E1 6AN", "occupants": "999999"},
                 {"address": "Bad postcode", "postcode": "NOT A POSTCODE"},
                 {"address": "   ", "postcode": "E1 6AN"}):
        r = client.post("/properties", data=data)
        assert r.status_code == 400, data
    r = client.post("/properties", data={"address": "  2  Spaced   Road ", "postcode": "n w 4 3 a b"})
    assert "NW4 3AB" in r.text and "2 Spaced Road" in r.text


def test_edit_property_validates_too(client):
    pid = add_property(client)
    r = client.post(f"/properties/{pid}/edit", data={"address": "x", "postcode": "E1 6AN", "rent_amount_gbp": "inf"})
    assert r.status_code == 400


def test_security_headers_present(client):
    h = client.get("/").headers
    assert "script-src 'self'" in h["content-security-policy"] and "frame-ancestors 'none'" in h["content-security-policy"]
    assert h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff"
    assert "referrer-policy" in h and "permissions-policy" in h
    assert "<script>" not in client.get("/").text  # no inline scripts for the policy to block


def test_hsts_only_with_https(app_module, monkeypatch):
    c = anon(app_module)
    assert "strict-transport-security" not in c.get("/").headers
    monkeypatch.setenv("COOKIE_SECURE", "true")
    assert "max-age=31536000" in c.get("/").headers["strict-transport-security"]


def test_cross_site_posts_are_blocked(client):
    r = client.post("/settings/reminders", data={}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/settings/reminders", data={}, headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert client.post("/settings/reminders", data={}, headers={"Origin": "http://testserver"}).status_code == 200


def test_logout_ends_the_session_for_good(client):
    stolen = client.cookies.get("lo_session")
    client.post("/logout")
    replay = TestClient(client.app)
    replay.cookies.set("lo_session", stolen)
    assert replay.get("/settings", follow_redirects=False).status_code in (303, 307)


def test_password_reset_logs_out_other_sessions_and_kills_other_links(app_module, monkeypatch):
    sent = []
    monkeypatch.setattr(app_module, "send", sent.append)
    laptop = new_client(app_module)
    phone = anon(app_module)
    phone.post("/forgot", data={"email": "jil@example.com"})
    phone.post("/forgot", data={"email": "jil@example.com"})
    links = [m.get_content().split("/reset/")[1].split()[0] for m in sent]
    r = phone.post(f"/reset/{links[0]}", data={"password": "a-brand-new-password"})
    assert "Password changed" in r.text
    assert laptop.get("/settings", follow_redirects=False).status_code in (303, 307)  # old login ended
    assert phone.get(f"/reset/{links[1]}").status_code == 400 or "expired" in phone.get(f"/reset/{links[1]}").text


def test_weak_passwords_refused():
    assert password_problem("password123") and password_problem("aaaaaaaaaaaa")
    assert password_problem("jil@example.com", "jil@example.com")
    assert password_problem("teapot-river-cloud") is None


def test_reset_emails_rate_limited(app_module, monkeypatch):
    sent = []
    monkeypatch.setattr(app_module, "send", sent.append)
    new_client(app_module)
    c = anon(app_module)
    for _ in range(6):
        assert c.post("/forgot", data={"email": "jil@example.com"}).status_code == 200
    assert len(sent) == 3


def test_signups_and_waitlist_rate_limited(app_module):
    c = anon(app_module)
    codes = [TestClient(app_module.app).post("/signup", data={"email": f"s{i}@x.com", "password": "teapot-river-cloud"},
                                             follow_redirects=False).status_code for i in range(11)]
    assert codes[:10] == [303] * 10 and codes[10] == 429
    codes = [c.post("/waitlist", data={"email": f"w{i}@x.com"}).status_code for i in range(11)]
    assert codes[-1] == 429


def test_right_to_rent_permission_cannot_end_before_check(client):
    pid = add_property(client)
    r = client.post(f"/properties/{pid}/right-to-rent", data={
        "tenant_name": "Ada", "checked_on": "2026-10-01", "time_limited": "yes", "permission_ends": "2020-01-01"})
    assert r.status_code == 400 and "before the date of the check" in r.text


def test_outside_england_notice(client):
    r = client.post("/properties", data={"address": "1 Castle St, Cardiff", "postcode": "CF10 1AA"})
    assert "isn&#39;t in England" in r.text or "isn't in England" in r.text
    pid = int(str(r.url).rstrip("/").split("/")[-1])
    assert "Rent Smart Wales" in client.get(f"/properties/{pid}/pack").text


def test_certificate_copies_to_tenants():
    today = date(2026, 11, 25)
    p = Property(user_id=1, address="x", postcode="E1 6AN", has_gas=False, tenancy_start=date(2026, 1, 1))
    p.certificates = [Certificate(property_id=1, cert_type="eicr", issue_date=date(2026, 3, 1), outcome="satisfactory",
                                  approved=True),
                      Certificate(property_id=1, cert_type="epc", issue_date=date(2020, 1, 1), epc_rating="C",
                                  approved=True, given_to_tenants_on=date(2026, 1, 1))]
    assert copies_check(p, today).status is Status.NEEDS_DETAILS and "electrical report" in copies_check(p, today).message
    p.certificates[0].given_to_tenants_on = date(2026, 5, 1)  # 61 days after the check
    assert copies_check(p, today).status is Status.FAILS_STANDARD
    p.certificates[0].given_to_tenants_on = date(2026, 3, 20)
    assert copies_check(p, today).status is Status.OK


def test_approve_records_copy_date(client):
    from tests.conftest import make_pdf
    pid = add_property(client)
    r = client.post(f"/properties/{pid}/certificates", files={"file": ("g.pdf", make_pdf(["x"]), "application/pdf")},
                    follow_redirects=False)
    cid = r.headers["location"].split("/")[2]
    r = client.post(f"/certificates/{cid}/approve", data={"cert_type": "gas_safety", "issue_date": "2026-11-01",
                                                          "given_to_tenants_on": "2099-01-01"})
    assert r.status_code == 400
    client.post(f"/certificates/{cid}/approve", data={"cert_type": "gas_safety", "issue_date": "2026-11-01",
                                                      "given_to_tenants_on": "2026-11-10"})
    with db() as s:
        assert s.get(Certificate, int(cid)).given_to_tenants_on == date(2026, 11, 10)


def test_assistant_brief_has_possession_and_copy_rules():
    from app.assistant import RULES_BRIEF
    assert "deposit was protected" in RULES_BRIEF and "within 28 days" in RULES_BRIEF and "Form 4A" in RULES_BRIEF
