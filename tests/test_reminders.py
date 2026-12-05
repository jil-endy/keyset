from datetime import date

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models import Certificate, Property, User
from app.reminders import build_email, reminders_for_user, run

TODAY = date(2026, 11, 24)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def make_user(session, email="jil@example.com", enabled=True, expiries=()):
    user = User(email=email, password_hash="x", name="Jil", reminders_enabled=enabled)
    session.add(user)
    session.commit()
    prop = Property(user_id=user.id, address="14 Elm Road", postcode="NW4 3AB", has_gas=False)
    session.add(prop)
    session.commit()
    for cert_type, expiry in expiries:
        session.add(Certificate(property_id=prop.id, cert_type=cert_type, expiry_date=expiry, approved=True))
    session.commit()
    session.refresh(user)
    return user


def test_reminds_only_on_milestone_days(session):
    user = make_user(session, expiries=[("eicr", date(2026, 12, 24)), ("epc", date(2026, 12, 25))])
    due = reminders_for_user(user, TODAY)
    assert [(r.label.split(" ")[0], r.days_left) for r in due] == [("Electrical", 30)]


def test_expiry_day_reminder(session):
    user = make_user(session, expiries=[("eicr", TODAY)])
    assert reminders_for_user(user, TODAY)[0].days_left == 0
    msg = build_email(user, reminders_for_user(user, TODAY), "https://app.example")
    assert msg["Subject"].startswith("Expires today")
    assert "https://app.example" in msg.get_content()


def test_unapproved_certificates_are_ignored(session):
    user = make_user(session)
    session.add(Certificate(property_id=user.properties[0].id, cert_type="eicr",
                            expiry_date=date(2027, 1, 23), approved=False))
    session.commit()
    session.refresh(user)
    assert reminders_for_user(user, TODAY) == []


def test_run_respects_opt_out_and_counts(session, capsys):
    make_user(session, "on@example.com", True, [("eicr", date(2027, 1, 23))])  # 60 days
    make_user(session, "off@example.com", False, [("eicr", date(2027, 1, 23))])
    assert run(session, today=TODAY) == 1
    out = capsys.readouterr().out
    assert "on@example.com" in out and "off@example.com" not in out
    assert "expires in 60 days" in out
