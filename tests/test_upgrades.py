"""Action plan, digest, AI assistant, document reading, report, export and demo account."""

import io
import json
import types
import zipfile
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app import assistant, doc_reader
from app.models import AssistantMessage, Property, User
from app.reminders import build_digest, digest_due, send_digests
from tests.conftest import make_pdf
from tests.test_app import add_property, app_module, client, new_client  # noqa: F401  (fixtures)


def db():
    import app.db
    return Session(app.db.engine)


def anon(app_module):
    c = TestClient(app_module.app)
    c.__enter__()
    return c


class FakeAnthropic:
    """Stands in for the Anthropic client; records requests and returns a fixed reply."""
    calls = []
    reply = "Your **gas safety record** is due soon.\n- Book an engineer\n- Upload the new record"

    def __init__(self, **kw):
        self.messages = self

    def create(self, **kw):
        FakeAnthropic.calls.append(kw)
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=FakeAnthropic.reply)])


@pytest.fixture
def fake_ai(monkeypatch):
    import anthropic
    FakeAnthropic.calls = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(anthropic, "Anthropic", FakeAnthropic)
    return FakeAnthropic


# ---------- action plan and digest ----------

def test_dashboard_and_plan_show_what_to_do(client):
    add_property(client)  # no certificates: everything missing
    dash = client.get("/").text
    assert "Do this next" in dash
    plan = client.get("/plan").text
    assert "Details to add" in plan and "Gas safety record" in plan and "14 Elm Road" in plan


def test_digest_monthly_once_and_respects_setting(client):
    add_property(client)
    with db() as s:
        user = s.exec(select(User)).one()
        assert digest_due(user, date(2026, 12, 1))
        sent = []
        import app.reminders as r
        r_send = r.send
        r.send = sent.append
        try:
            assert send_digests(s, date(2026, 12, 1), "https://x.example") == 1
            assert send_digests(s, date(2026, 12, 15), "https://x.example") == 0  # once a month
            assert send_digests(s, date(2027, 1, 2), "https://x.example") == 1
        finally:
            r.send = r_send
        assert "to do" in sent[0]["Subject"] and "https://x.example/plan" in sent[0].get_content()
    client.post("/settings/digest", data={})
    with db() as s:
        assert not digest_due(s.exec(select(User)).one(), date(2027, 2, 1))


def test_build_digest_groups_items():
    from app.plan import ActionItem
    from app.rules import Status
    items = [ActionItem(1, "1 A St", "EICR", "Expired on 1 Jan 2026.", Status.EXPIRED, None, "/"),
             ActionItem(1, "1 A St", "EPC", "Expires in 20 days.", Status.DUE_SOON, None, "/")]
    msg = build_digest(User(email="a@b.c", password_hash="x", name="Jil"), items, "https://x", date(2026, 12, 1))
    body = msg.get_content()
    assert "1 urgent" in msg["Subject"] and "Do now:" in body and "Coming up" in body


# ---------- assistant ----------

def test_assistant_offline_gives_action_plan(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    add_property(client)
    r = client.post("/assistant", data={"question": "What's due?"})
    assert r.status_code == 200 and "Gas safety record" in r.text and "isn't switched on" in r.text


def test_assistant_uses_records_and_rules(client, fake_ai):
    add_property(client, address="22 Oak Avenue")
    r = client.post("/assistant", data={"question": "What do I need to do?"})
    assert r.status_code == 200
    assert "<strong>gas safety record</strong>" in r.text and "<li>Book an engineer</li>" in r.text
    call = fake_ai.calls[-1]
    assert "22 Oak Avenue" in call["system"] and "Renters' Rights Act" in call["system"]
    assert call["messages"][-1] == {"role": "user", "content": "What do I need to do?"}
    client.post("/assistant", data={"question": "And next?"})
    assert [m["role"] for m in fake_ai.calls[-1]["messages"]] == ["user", "assistant", "user"]


def test_assistant_escapes_html_and_limits(client, fake_ai, monkeypatch):
    fake_ai.reply = "<script>alert(1)</script> fine"
    r = client.post("/assistant", data={"question": "<b>hi</b>"})
    assert "<script>alert(1)" not in r.text and "&lt;script&gt;" in r.text and "&lt;b&gt;hi" in r.text
    monkeypatch.setattr(assistant, "DAILY_LIMIT", 1)
    r = client.post("/assistant", data={"question": "again"})
    assert r.status_code == 400 and "limit of 1" in r.text
    assert client.post("/assistant", data={"question": "x" * 2000}).status_code == 400


def test_assistant_failure_is_friendly(client, monkeypatch):
    import anthropic
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")

    class Broken:
        def __init__(self, **kw):
            self.messages = self

        def create(self, **kw):
            raise RuntimeError("down")
    monkeypatch.setattr(anthropic, "Anthropic", Broken)
    r = client.post("/assistant", data={"question": "hello"})
    assert r.status_code == 400 and "answer just now" in r.text
    with db() as s:
        assert s.exec(select(AssistantMessage)).all() == []  # nothing half-saved


def test_assistant_history_is_private_and_clearable(app_module, fake_ai):
    a = new_client(app_module)
    a.post("/assistant", data={"question": "my secret question"})
    b = new_client(app_module, email="b@example.com")
    assert "my secret question" not in b.get("/assistant").text
    a.post("/assistant/clear")
    assert "my secret question" not in a.get("/assistant").text


# ---------- document reading ----------

def test_document_text_rules_fill_the_form(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    pid = add_property(client)
    pdf = make_pdf(["Deposit Protection Certificate", "Tenancy Deposit Scheme (TDS)",
                    "Deposit amount: £1,850.00", "Date protected: 12/10/2026", "Tenancy start date: 01/10/2026",
                    "Tenants: Ada Obi and Tom Reyes"])
    r = client.post(f"/properties/{pid}/tenancy/read", files={"file": ("cert.pdf", pdf, "application/pdf")})
    assert r.status_code == 200 and "from your deposit protection certificate" in r.text
    assert 'value="1850.00" data-suggested' in r.text and 'value="2026-10-12" data-suggested' in r.text
    assert 'value="tds" selected' in r.text and "Ada Obi, Tom Reyes" in r.text
    with db() as s:
        assert s.get(Property, pid).deposit_amount_gbp is None  # nothing saved until the landlord saves


def test_document_ai_path(client, fake_ai):
    fake_ai.reply = json.dumps({"doc_type": "hmo_licence", "hmo_licence_number": "HMO/22/9",
                                "hmo_licence_expiry": "2028-04-30", "tenants": []})
    pid = add_property(client)
    r = client.post(f"/properties/{pid}/tenancy/read",
                    files={"file": ("l.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 40, "image/png")})
    assert "from your HMO licence" in r.text and 'value="HMO/22/9"' in r.text and "2028-04-30" in r.text
    assert fake_ai.calls[-1]["messages"][0]["content"][0]["type"] == "image"


def test_document_rejects_other_files(client):
    pid = add_property(client)
    r = client.post(f"/properties/{pid}/tenancy/read", files={"file": ("x.txt", b"hello", "text/plain")})
    assert r.status_code == 400


def test_parse_ai_facts_ignores_bad_values():
    f = doc_reader.parse_ai_facts('{"doc_type": "nonsense", "deposit_amount_gbp": "lots", '
                                  '"tenancy_start": "31/12/2026", "deposit_scheme": "bank"}')
    assert f.doc_type is None and f.deposit_amount_gbp is None and f.tenancy_start is None and f.deposit_scheme is None


# ---------- report and export ----------

def test_compliance_report_pdf(client):
    pid = add_property(client)
    client.post(f"/properties/{pid}/tenancy", data={"tenancy_start": "2026-10-01"})
    r = client.get("/report.pdf")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF") and len(r.content) > 1500
    import pdfplumber
    with pdfplumber.open(io.BytesIO(r.content)) as pdf:
        text = "\n".join(p.extract_text() or "" for p in pdf.pages)
    assert "Rental compliance report" in text and "14 Elm Road" in text and "Landlord register" in text


def test_data_export_zip(client):
    pid = add_property(client)
    client.post(f"/properties/{pid}/right-to-rent", data={"tenant_name": "Ada", "checked_on": "2026-08-25"})
    client.post(f"/properties/{pid}/evidence", data={"occurred_on": "2026-11-01", "category": "repair", "title": "Tap"},
                files={"file": ("note.txt", b"hello", "text/plain")})
    r = client.get("/settings/export.zip")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    data = json.loads(z.read("keyset-data.json"))
    assert "password_hash" not in data["account"] and "calendar_token" not in data["account"]
    prop = data["properties"][0]
    assert prop["right_to_rent_checks"][0]["tenant_name"] == "Ada" and prop["evidence_log"][0]["title"] == "Tap"
    assert any(n.startswith("files/") for n in z.namelist())


def test_report_and_export_need_login(app_module):
    c = anon(app_module)
    assert c.get("/report.pdf", follow_redirects=False).status_code in (303, 307)
    assert c.get("/settings/export.zip", follow_redirects=False).status_code in (303, 307)


# ---------- demo ----------

def test_demo_account(app_module):
    c = anon(app_module)
    r = c.post("/demo")
    assert r.status_code == 200 and "exploring a demo account" in r.text
    assert "7 Mill Lane" in r.text and "Do this next" in r.text
    assert "Delete my account" not in c.get("/settings").text
    with db() as s:
        demo = s.exec(select(User).where(User.is_demo == True)).one()  # noqa: E712
        assert demo.reminders_enabled is False and not digest_due(demo, date(2027, 1, 1))


def test_demo_rate_limited_and_cleaned_up(app_module):
    from app.demo import cleanup_demos
    c = anon(app_module)
    app_module.demo_limiter.reset("demo:testclient")
    for _ in range(5):
        assert c.post("/demo").status_code == 200
    assert c.post("/demo").status_code == 429
    app_module.demo_limiter.reset("demo:testclient")
    with db() as s:
        assert len(s.exec(select(User)).all()) == 5
        later = datetime.now(timezone.utc) + timedelta(hours=25)
        assert cleanup_demos(s, app_module.UPLOAD_DIR, now=later) == 5
        assert s.exec(select(Property)).all() == []


def test_demo_assistant_limit(app_module, fake_ai):
    c = anon(app_module)
    app_module.demo_limiter.reset("demo:testclient")
    c.post("/demo")
    for _ in range(assistant.DEMO_LIMIT):
        assert c.post("/assistant", data={"question": "hi"}).status_code == 200
    assert c.post("/assistant", data={"question": "hi"}).status_code == 400
    app_module.demo_limiter.reset("demo:testclient")
