"""Numbers for the private owner dashboard (/admin).

Account-level information only: when people joined, how far they got, what they pay and when they were last
active. It never reads landlords' certificates, tenants, documents or notes.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func
from sqlmodel import Session, select

from app.billing import prices
from app.models import Certificate, Property, SubscriptionEvent, User, WaitlistSignup

PAYING = ("active", "cancelling", "past_due")


def owner_stats(session: Session, today: date | None = None) -> dict:
    today = today or date.today()
    now = datetime.now(timezone.utc)
    real = select(User).where((User.is_demo == None) | (User.is_demo == False))  # noqa: E711,E712
    users = session.exec(real).all()

    def joined_since(days: int) -> int:
        cutoff = now - timedelta(days=days)
        return sum(1 for u in users if _aware(u.created_at) >= cutoff)

    props = dict(session.exec(select(Property.user_id, func.count(Property.id)).group_by(Property.user_id)).all())
    certs = dict(session.exec(
        select(Property.user_id, func.count(Certificate.id))
        .join(Certificate, Certificate.property_id == Property.id)
        .where(Certificate.approved == True)  # noqa: E712
        .group_by(Property.user_id)).all())

    status = {s: sum(1 for u in users if u.plan_status == s) for s in ("active", "cancelling", "past_due", "cancelled")}
    monthly = prices()["month"]
    yearly = prices()["year"]
    mrr = sum(monthly if u.plan_interval != "year" else yearly / 12 for u in users if u.plan_status in ("active", "past_due"))

    attention = []
    for u in users:
        if u.plan_status == "past_due":
            attention.append({"email": u.email, "what": "Card payment failed. Stripe is retrying; they've been emailed."})
    for ev in session.exec(select(SubscriptionEvent).where(SubscriptionEvent.kind == "refund_failed")
                           .order_by(SubscriptionEvent.created_at.desc()).limit(20)).all():
        owner = session.get(User, ev.user_id)
        attention.append({"email": owner.email if owner else f"user {ev.user_id}",
                          "what": f"Automatic refund failed ({ev.detail}). Send it from Stripe within 14 days."})

    accounts = sorted(users, key=lambda u: _aware(u.created_at), reverse=True)[:300]
    demo_now = session.exec(select(func.count(User.id)).where(User.is_demo == True)).one()  # noqa: E712
    return {
        "total": len(users),
        "new_today": sum(1 for u in users if _aware(u.created_at).date() == today),
        "new_7": joined_since(7),
        "new_30": joined_since(30),
        "funnel": [
            ("Created an account", len(users)),
            ("Added a property", sum(1 for u in users if props.get(u.id))),
            ("Approved a certificate", sum(1 for u in users if certs.get(u.id))),
            ("Used Keyset in the last 7 days", sum(1 for u in users if u.last_seen_on and u.last_seen_on >= today - timedelta(days=7))),
            ("Subscribed (paying)", sum(1 for u in users if u.plan_status in PAYING)),
        ],
        "status": status,
        "paying": sum(status[s] for s in PAYING),
        "mrr": round(mrr, 2),
        "demo_now": demo_now,
        "waitlist": session.exec(select(func.count(WaitlistSignup.id))).one(),
        "attention": attention,
        "accounts": [{
            "email": u.email, "name": u.name, "joined": _aware(u.created_at).date(), "properties": props.get(u.id, 0),
            "certificates": certs.get(u.id, 0), "plan": _plan_label(u), "last_seen": u.last_seen_on,
        } for u in accounts],
        "shown": len(accounts),
    }


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _plan_label(u: User) -> str:
    return {
        "active": f"Paying ({u.plan_interval or 'month'}ly)", "cancelling": "Cancelled, access until renewal",
        "past_due": "Payment failed", "cancelled": "Cancelled",
    }.get(u.plan_status or "", "Free")
