"""Subscriptions through Stripe, built to the UK subscription contract rules (DMCC Act 2024).

The regime is expected to start in spring 2027. Built in from the start:
- key information shown on the page before anyone subscribes (price, how often, renewal, how to cancel,
  cooling-off rights);
- a 14-day cooling-off period after signing up, and after each renewal of a yearly plan, with a
  proportionate refund if someone cancels in it;
- reminder notices by email: every 6 months for monthly plans, 30 and 7 days before renewal for yearly plans;
- cancelling online in one step, with a written confirmation;
- every notice and change kept as a SubscriptionEvent.

Billing stays switched off until STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET and the price IDs are set.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from sqlmodel import Session, select

from app.mailer import new_message, send
from app.models import SubscriptionEvent, User

COOLING_OFF_DAYS = 14
STRIPE_API = "https://api.stripe.com/v1"
WEBHOOK_TOLERANCE = 300  # seconds


def prices() -> dict:
    monthly = float(os.getenv("PLAN_MONTHLY_GBP", "15"))
    yearly = float(os.getenv("PLAN_YEARLY_GBP", str(monthly * 10)))
    return {"month": monthly, "year": yearly}


def enabled() -> bool:
    return all(os.getenv(k) for k in ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_PRICE_MONTHLY",
                                      "STRIPE_PRICE_YEARLY"))


def key_information(interval: str) -> list[str]:
    price = prices()[interval]
    every = "month" if interval == "month" else "year"
    lines = [
        f"£{price:,.2f} a {every}, including VAT if we charge it. Paid by card through Stripe.",
        f"Renews automatically every {every} until you cancel. Your card is charged on each renewal date.",
        "Cancel online at any time in Settings, in one step. You keep access until the end of the period you've paid for.",
        f"You can cancel within {COOLING_OFF_DAYS} days of subscribing and get a refund, minus a proportionate amount "
        "for the days you've used.",
    ]
    if interval == "month":
        lines.append("We'll email you a reminder at least every 6 months, before a payment is taken.")
    else:
        lines.append(f"We'll email you 30 and 7 days before each renewal. After each yearly renewal you get another "
                     f"{COOLING_OFF_DAYS}-day cooling-off period.")
    return lines


def log_event(session: Session, user: User, kind: str, detail: str = "") -> None:
    session.add(SubscriptionEvent(user_id=user.id, kind=kind, detail=detail[:2000]))


# ---------- Stripe API (no SDK needed; one function to swap out in tests) ----------

def _http(method: str, path: str, data: dict | None = None) -> dict:
    body = urllib.parse.urlencode(data or {}).encode() if data else None
    req = urllib.request.Request(f"{STRIPE_API}{path}", data=body, method=method, headers={
        "Authorization": f"Bearer {os.environ['STRIPE_SECRET_KEY']}",
        "Content-Type": "application/x-www-form-urlencoded",
    })
    with urllib.request.urlopen(req, timeout=20) as resp:  # nosec B310: fixed https URL
        return json.loads(resp.read())


def stripe(method: str, path: str, data: dict | None = None) -> dict:
    return _http(method, path, data)


def create_checkout(user: User, interval: str, success_url: str, cancel_url: str) -> str:
    price_id = os.environ["STRIPE_PRICE_MONTHLY" if interval == "month" else "STRIPE_PRICE_YEARLY"]
    data = {
        "mode": "subscription",
        "line_items[0][price]": price_id,
        "line_items[0][quantity]": "1",
        "client_reference_id": str(user.id),
        "metadata[interval]": interval,
        "subscription_data[metadata][user_id]": str(user.id),
        "success_url": success_url,
        "cancel_url": cancel_url,
    }
    if user.stripe_customer_id:
        data["customer"] = user.stripe_customer_id
    else:
        data["customer_email"] = user.email
    return stripe("POST", "/checkout/sessions", data)["url"]


def verify_signature(payload: bytes, header: str, secret: str, now: float | None = None) -> bool:
    """Check Stripe's Stripe-Signature header (t=timestamp,v1=hmac-sha256 of 't.payload')."""
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        timestamp = int(parts["t"])
    except (ValueError, KeyError):
        return False
    if abs((now or time.time()) - timestamp) > WEBHOOK_TOLERANCE:
        return False
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    signatures = [v for k, v in (i.split("=", 1) for i in header.split(",")) if k == "v1"]
    return any(hmac.compare_digest(expected, s) for s in signatures)


def _day(ts) -> date | None:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).date() if ts else None


def handle_event(session: Session, event: dict, today: date | None = None) -> None:
    today = today or date.today()
    kind = event.get("type", "")
    obj = event.get("data", {}).get("object", {})
    user = None
    if kind == "checkout.session.completed":
        ref = obj.get("client_reference_id")
        user = session.get(User, int(ref)) if ref and str(ref).isdigit() else None
    elif obj.get("customer"):
        user = session.exec(select(User).where(User.stripe_customer_id == obj["customer"])).first()
    if user is None:
        logging.getLogger(__name__).info("Stripe event %s for an unknown customer", kind)
        return

    if kind == "checkout.session.completed":
        user.stripe_customer_id = obj.get("customer") or user.stripe_customer_id
        user.stripe_subscription_id = obj.get("subscription") or user.stripe_subscription_id
        user.plan_interval = (obj.get("metadata") or {}).get("interval", "month")
        user.plan_status = "active"
        user.subscribed_on = today
        user.cooling_off_ends = today + timedelta(days=COOLING_OFF_DAYS)
        user.last_reminder_on = None
        log_event(session, user, "subscribed", f"{user.plan_interval}ly plan; cooling-off until "
                                               f"{user.cooling_off_ends.isoformat()}")
        _notify(user, "Your Keyset subscription has started", [
            f"Thanks for subscribing to the {user.plan_interval}ly plan.",
            *key_information(user.plan_interval),
            f"Your cooling-off period ends on {user.cooling_off_ends.day} {user.cooling_off_ends:%B %Y}.",
        ])
    elif kind == "invoice.paid":
        user.last_payment_intent = obj.get("payment_intent") or user.last_payment_intent
        user.last_payment_pence = obj.get("amount_paid")
        user.last_payment_on = _day(obj.get("created")) or today
        lines = (obj.get("lines") or {}).get("data") or []
        if lines and lines[0].get("period", {}).get("end"):
            user.renews_on = _day(lines[0]["period"]["end"])
        if obj.get("billing_reason") == "subscription_cycle":
            detail = f"Paid £{(obj.get('amount_paid') or 0) / 100:,.2f}"
            if user.plan_interval == "year":  # renewal cooling-off for contracts of 12 months or more
                user.cooling_off_ends = user.last_payment_on + timedelta(days=COOLING_OFF_DAYS)
                detail += f"; renewal cooling-off until {user.cooling_off_ends.isoformat()}"
                _notify(user, "Your Keyset plan has renewed", [
                    f"Your yearly plan renewed and we took £{(obj.get('amount_paid') or 0) / 100:,.2f}.",
                    f"You can still cancel for a refund (minus the days used) until "
                    f"{user.cooling_off_ends.day} {user.cooling_off_ends:%B %Y}.",
                ])
            log_event(session, user, "renewed", detail)
        if user.plan_status == "past_due":
            user.plan_status = "active"
    elif kind == "invoice.payment_failed":
        user.plan_status = "past_due"
        log_event(session, user, "payment_failed")
    elif kind == "customer.subscription.updated":
        if obj.get("current_period_end"):
            user.renews_on = _day(obj["current_period_end"])
        if obj.get("cancel_at_period_end"):
            user.plan_status = "cancelling"
        elif obj.get("status") in ("active", "trialing"):
            user.plan_status = "active"
        elif obj.get("status") in ("past_due", "unpaid"):
            user.plan_status = "past_due"
    elif kind == "customer.subscription.deleted":
        user.plan_status = "cancelled"
        user.renews_on = None
        user.cooling_off_ends = None
        log_event(session, user, "cancelled", "Subscription ended")
    session.add(user)
    session.commit()


def in_cooling_off(user: User, today: date | None = None) -> bool:
    today = today or date.today()
    return bool(user.cooling_off_ends and today <= user.cooling_off_ends and user.plan_status in ("active", "cancelling"))


def refund_pence(user: User, today: date | None = None) -> int:
    """The last payment, minus a proportionate amount for the days used since it was taken."""
    today = today or date.today()
    if not user.last_payment_pence or not user.last_payment_on:
        return 0
    period_days = 365 if user.plan_interval == "year" else 30
    used = min(max((today - user.last_payment_on).days, 0), period_days)
    return max(int(user.last_payment_pence * (period_days - used) / period_days), 0)


def cancel(session: Session, user: User, today: date | None = None) -> str:
    """Cancel in one step. In a cooling-off period: end now with a refund. Otherwise: end when the paid period ends."""
    today = today or date.today()
    if not user.stripe_subscription_id or user.plan_status in (None, "cancelled"):
        return "You don't have an active subscription."
    if in_cooling_off(user, today):
        refund = refund_pence(user, today)
        stripe("DELETE", f"/subscriptions/{user.stripe_subscription_id}")
        if refund and user.last_payment_intent:
            stripe("POST", "/refunds", {"payment_intent": user.last_payment_intent, "amount": str(refund)})
            log_event(session, user, "refunded", f"£{refund / 100:,.2f}")
        user.plan_status, user.renews_on, user.cooling_off_ends = "cancelled", None, None
        message = (f"Your subscription is cancelled. We're refunding £{refund / 100:,.2f} to your card within "
                   "14 days." if refund else "Your subscription is cancelled.")
    else:
        result = stripe("POST", f"/subscriptions/{user.stripe_subscription_id}", {"cancel_at_period_end": "true"})
        user.renews_on = _day(result.get("current_period_end")) or user.renews_on
        user.plan_status = "cancelling"
        end = user.renews_on
        message = (f"Your subscription is cancelled. You keep access until {end.day} {end:%B %Y} and won't be "
                   "charged again." if end else "Your subscription is cancelled and won't renew.")
    log_event(session, user, "cancel_requested", message)
    session.add(user)
    session.commit()
    _notify(user, "You've cancelled your Keyset subscription", [message])
    return message


# ---------- reminder notices ----------

def reminder_due(user: User, today: date) -> bool:
    if user.plan_status != "active" or not user.renews_on or user.renews_on < today:
        return False
    if user.plan_interval == "year":
        milestones = [user.renews_on - timedelta(days=30), user.renews_on - timedelta(days=7)]
        return any(m <= today and (user.last_reminder_on is None or user.last_reminder_on < m) for m in milestones)
    anchor = user.last_reminder_on or user.subscribed_on
    return bool(anchor and (user.renews_on - anchor).days >= 180 and (user.renews_on - today).days <= 7)


def send_reminders(session: Session, today: date, app_url: str, dry_run: bool = False) -> int:
    sent = 0
    for user in session.exec(select(User).where(User.plan_status == "active")).all():
        if not reminder_due(user, today):
            continue
        price = prices()[user.plan_interval or "month"]
        lines = [
            f"Your {user.plan_interval or 'month'}ly Keyset plan renews on {user.renews_on.day} "
            f"{user.renews_on:%B %Y}, when we'll take £{price:,.2f} from your card.",
            "Nothing to do if you'd like to keep it.",
            f"To cancel, go to {app_url.rstrip('/')}/billing and press “Cancel subscription”. It takes one step.",
        ]
        if dry_run:
            print(f"[dry run] renewal reminder to {user.email}")
            continue
        try:
            _notify(user, "Reminder: your Keyset plan renews soon", lines, raise_errors=True)
        except Exception:
            logging.getLogger(__name__).exception("Renewal reminder failed for user %s", user.id)
            continue
        user.last_reminder_on = today
        log_event(session, user, "reminder", lines[0])
        session.add(user)
        session.commit()
        sent += 1
    return sent


def _notify(user: User, subject: str, lines: list[str], raise_errors: bool = False) -> None:
    body = "\n\n".join([f"Hi {user.name or 'there'},", *lines, "Keyset"])
    try:
        send(new_message(user.email, subject, body))
    except Exception:
        if raise_errors:
            raise
        logging.getLogger(__name__).exception("Billing email failed for user %s", user.id)
