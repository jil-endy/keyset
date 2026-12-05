"""Landlord register deadlines, legal pages, cookie opt-out, account deletion and search files."""

import json
import re
from datetime import date

from sqlmodel import Session, select

from app.models import Property, User, WaitlistSignup
from app.register import region_from_postcode
from app.rules import Status
from app.tenancy import register_check, register_info
from fastapi.testclient import TestClient

from tests.test_app import PASSWORD, add_property, app_module, client, new_client  # noqa: F401  (fixtures)


def test_region_from_postcode():
    assert region_from_postcode("NW4 3AB") == ("london", False)
    assert region_from_postcode("b1 1aa") == ("west_midlands", False)
    assert region_from_postcode("BS1 4ST") == ("south_west", False)
    assert region_from_postcode("S1 2HE") == ("yorkshire", True)  # crosses a border: ask to check
    assert region_from_postcode("CF10 1AA") == (None, False)       # Wales
    assert region_from_postcode("rubbish") == (None, False)


def test_register_check_deadlines():
    p = Property(user_id=1, address="x", postcode="B1 1AA", tenancy_start=date(2026, 1, 1))
    assert register_check(p, date(2026, 11, 25)).status is Status.OK
    soon = register_check(p, date(2027, 2, 1))
    assert soon.status is Status.DUE_SOON and "14 Mar 2027" in soon.message
    assert register_check(p, date(2027, 3, 15)).status is Status.OVERDUE
    p.registered_on, p.registration_number = date(2027, 1, 5), "PRN123"
    done = register_check(p, date(2027, 3, 15))
    assert done.status is Status.OK and "PRN123" in done.message
    p.register_region = "south_west"
    assert register_info(p)["deadline"] == date(2027, 11, 14) and not register_info(p)["guessed"]
    assert register_check(Property(user_id=1, address="x", postcode="CF10 1AA"), date(2026, 11, 25)) is None


def test_register_region_saved_and_shown_on_pack(client):
    pid = add_property(client)  # NW4: London
    pack = client.get(f"/properties/{pid}/pack").text
    assert "Register by 14 Oct 2027" in pack and "worked out from the postcode" in pack
    client.post(f"/properties/{pid}/tenancy", data={"register_region": "west_midlands"})
    assert "Register by 14 Mar 2027" in client.get(f"/properties/{pid}/pack").text
    assert client.get(f"/api/properties/{pid}/pack").json()["register_by"] == "2027-03-14"


def test_legal_pages_public_with_footer(app_module):
    c = anon(app_module)
    for path in ("/privacy", "/terms", "/cookies"):
        r = c.get(path)
        assert r.status_code == 200 and 'href="/privacy"' in r.text and "not legal advice" in r.text
    assert "Anthropic" in c.get("/privacy").text and "ico.org.uk" in c.get("/privacy").text


def test_no_third_party_requests_on_pages(app_module):
    html = anon(app_module).get("/").text
    assert "googleapis" not in html and "gstatic" not in html
    for src in re.findall(r'(?:src|href)="(https?://[^"]+)"', html):
        assert src.startswith("http://testserver"), src  # only canonical/og links to ourselves


def test_price_test_opt_out(app_module):
    c = anon(app_module)
    c.post("/cookies/price-test", data={"choice": "out"})
    assert "&pound;9<small>" in c.get("/").text
    c.post("/waitlist", data={"email": "opt@example.com"})
    import app.db
    with Session(app.db.engine) as s:
        signup = s.exec(select(WaitlistSignup)).one()
        assert signup.variant == "none" and signup.price_gbp == 9
    stats = app_module.price_test_stats(Session(app.db.engine))
    assert sum(r["signups"] for r in stats) == 0 and sum(r["visits"] for r in stats) == 0
    assert "Join the price test again" in c.get("/cookies").text


def test_delete_account_needs_password_and_removes_everything(client, app_module):
    pid = add_property(client)
    client.post(f"/properties/{pid}/right-to-rent", data={"tenant_name": "Ada", "checked_on": "2026-08-25"})
    client.post(f"/properties/{pid}/evidence", data={"occurred_on": "2026-11-01", "category": "repair", "title": "Tap"},
                files={"file": ("note.txt", b"hello", "text/plain")})
    r = client.post("/settings/delete-account", data={"password": "wrong"})
    assert r.status_code == 400 and "not deleted" in r.text
    files_before = list((app_module.UPLOAD_DIR).glob("*"))
    r = client.post("/settings/delete-account", data={"password": PASSWORD})
    assert r.status_code == 200 and "have been deleted" in r.text
    import app.db
    with Session(app.db.engine) as s:
        assert s.exec(select(User)).all() == [] and s.exec(select(Property)).all() == []
    assert all(not f.exists() for f in files_before)
    assert client.get("/settings", follow_redirects=False).status_code in (303, 307)


def test_robots_sitemap_and_meta(app_module, monkeypatch):
    monkeypatch.setenv("APP_URL", "https://keyset.example")
    c = anon(app_module)
    robots = c.get("/robots.txt").text
    assert "Disallow: /properties" in robots and "Sitemap: https://keyset.example/sitemap.xml" in robots
    assert "<loc>https://keyset.example/privacy</loc>" in c.get("/sitemap.xml").text
    home = c.get("/").text
    assert '<meta name="description"' in home and 'og:image" content="https://keyset.example/static/og-image.png"' in home
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', home, re.S).group(1))
    assert ld["@graph"][1]["@type"] == "FAQPage" and len(ld["@graph"][1]["mainEntity"]) >= 5
    assert c.get("/static/og-image.png").status_code == 200
    assert 'name="robots" content="noindex"' in c.get("/login").text


def test_logged_in_pages_are_noindex(client):
    assert 'name="robots" content="noindex"' in client.get("/").text


def anon(app_module):
    c = TestClient(app_module.app)
    c.__enter__()  # runs start-up, which creates the tables
    return c


def test_gzip_compresses_css_and_login_page(app_module):
    with TestClient(app_module.app) as c:
        for path in ("/static/app.css", "/login"):
            r = c.get(path, headers={"Accept-Encoding": "gzip"})
            assert r.status_code == 200, path
            assert r.headers.get("content-encoding") == "gzip", path
            assert "accept-encoding" in r.headers.get("vary", "").lower(), path
        # Without gzip support the browser still gets plain text.
        r = c.get("/static/app.css", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in r.headers


CRON_KEY = "c" * 40


def test_cron_url_is_off_without_a_secret(app_module, monkeypatch):
    monkeypatch.delenv("CRON_SECRET", raising=False)
    with TestClient(app_module.app) as c:
        assert c.post("/internal/cron/daily").status_code == 404
        assert c.post("/internal/cron/daily", headers={"Authorization": "Bearer "}).status_code == 404
    monkeypatch.setenv("CRON_SECRET", "too-short")
    with TestClient(app_module.app) as c:
        assert c.post("/internal/cron/daily", headers={"Authorization": "Bearer too-short"}).status_code == 404


def test_cron_url_needs_the_right_secret(app_module, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON_KEY)
    with TestClient(app_module.app) as c:
        assert c.post("/internal/cron/daily").status_code == 404
        assert c.post("/internal/cron/daily", headers={"Authorization": "Bearer wrong" + CRON_KEY}).status_code == 404
        assert c.get("/internal/cron/daily", headers={"Authorization": f"Bearer {CRON_KEY}"}).status_code == 405


def test_cron_url_runs_the_daily_job(app_module, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON_KEY)
    monkeypatch.setenv("EMAIL_BACKEND", "console")
    with TestClient(app_module.app) as c:
        r = c.post("/internal/cron/daily", headers={"Authorization": f"Bearer {CRON_KEY}"})
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"reminders", "digests", "rent_alerts", "renewals", "failures"}
    assert body["failures"] == 0


def test_cron_url_reports_failures_as_500(app_module, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON_KEY)
    import app.reminders
    monkeypatch.setattr(app.reminders, "run_all", lambda session: ({"reminders": 0}, ["user 1: SMTPException"]))
    with TestClient(app_module.app) as c:
        r = c.post("/internal/cron/daily", headers={"Authorization": f"Bearer {CRON_KEY}"})
    assert r.status_code == 500 and r.json()["failures"] == 1


def test_cron_ping_calls_the_daily_url(monkeypatch, capsys):
    import io
    import app.cron_ping as cron_ping
    seen = {}

    class Reply(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(request, timeout):
        seen["url"], seen["auth"], seen["method"] = request.full_url, request.headers["Authorization"], request.get_method()
        return Reply(b'{"reminders": 0, "failures": 0}')

    monkeypatch.setattr(cron_ping.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("APP_URL", "https://keyset.example/")
    monkeypatch.setenv("CRON_SECRET", CRON_KEY)
    assert cron_ping.main() == 0
    assert seen == {"url": "https://keyset.example/internal/cron/daily", "auth": f"Bearer {CRON_KEY}", "method": "POST"}
    monkeypatch.delenv("CRON_SECRET")
    assert cron_ping.main() == 2
