"""Free trial and what needs a subscription.

- When paid plans are switched on, each account gets a free trial (TRIAL_DAYS, default 14). No card is taken,
  so nothing is ever charged automatically and no trial can roll into a paid plan by surprise.
- After the trial, landlords can still log in, see their records, download them, export everything and delete
  their account. Adding or changing records, Ask AI, sending to tenants and reminder emails need a plan.
- While paid plans are switched off, everything stays free and no trial clock runs.
- A failed payment keeps access while Stripe retries. A cancelled plan keeps access to the end of the paid period.
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta

from sqlmodel import Session, select

from app import billing
from app.models import User

# Write actions that stay open to everyone: signing in and out, paying, settings (including deleting the account
# and exporting data), the owner pages, the demo and the founding list.
ALWAYS_OPEN = ("/login", "/logout", "/signup", "/forgot", "/reset", "/billing", "/settings", "/admin", "/demo",
               "/waitlist", "/internal", "/cookies")


def trial_days() -> int:
    try:
        return max(1, int(os.getenv("TRIAL_DAYS", "14")))
    except ValueError:
        return 14


def _is_admin(user: User) -> bool:
    admins = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}
    return user.email.lower() in admins


def start_trial_if_needed(user: User, today: date | None = None) -> bool:
    """Give an account its trial the first time payments are on. Returns True if it changed the user."""
    if user.trial_ends_on or not billing.enabled() or user.is_demo:
        return False
    user.trial_ends_on = (today or date.today()) + timedelta(days=trial_days())
    return True


def state(user: User, today: date | None = None) -> dict:
    """What the landlord can do now. mode: free (payments off), paid, trial or ended."""
    today = today or date.today()
    if not billing.enabled() or user.is_demo or _is_admin(user):
        return {"mode": "free", "can_edit": True}
    if user.plan_status in ("active", "past_due"):
        return {"mode": "paid", "can_edit": True}
    if user.plan_status == "cancelling" and (user.renews_on is None or today <= user.renews_on):
        return {"mode": "paid", "can_edit": True}
    if user.trial_ends_on is None or today <= user.trial_ends_on:
        days = (user.trial_ends_on - today).days if user.trial_ends_on else trial_days()
        return {"mode": "trial", "can_edit": True, "days_left": days, "ends_on": user.trial_ends_on}
    return {"mode": "ended", "can_edit": False, "ended_on": user.trial_ends_on}


def can_edit(user: User, today: date | None = None) -> bool:
    return state(user, today)["can_edit"]


def path_needs_plan(method: str, path: str) -> bool:
    return method in ("POST", "PUT", "PATCH", "DELETE") and not path.startswith(ALWAYS_OPEN)


# ---------- emails ----------

def send_trial_notices(session: Session, today: date, app_url: str, dry_run: bool = False,
                       failures: list[str] | None = None) -> int:
    """3 days before the trial ends, and the day after it ends. Each is sent once."""
    from app.mailer import new_message, send

    if not billing.enabled():
        return 0
    sent = 0
    price = billing.prices()["month"]
    for user in session.exec(select(User).where(User.trial_ends_on != None)).all():  # noqa: E711
        if user.is_demo or user.plan_status in ("active", "past_due", "cancelling"):
            continue
        ends = user.trial_ends_on
        if user.trial_notice != "3days" and user.trial_notice != "ended" and ends - timedelta(days=3) <= today <= ends:
            notice, subject = "3days", "Your Keyset free trial ends soon"
            lines = [f"Your free trial ends on {ends.day} {ends:%B %Y}.",
                     f"To keep your reminders and keep adding records, choose a plan at {app_url}/billing "
                     f"(£{price:,.0f} a month for all your properties, cancel any time).",
                     "If you don't, nothing is charged. You can still log in, see and download your records."]
        elif user.trial_notice != "ended" and today > ends:
            notice, subject = "ended", "Your Keyset free trial has ended"
            lines = ["Your free trial has ended, so we've stopped sending reminder emails.",
                     "Your records are safe. You can still log in, see your deadlines, download your files and "
                     "export everything from Settings.",
                     f"To switch reminders back on and keep adding records, choose a plan at {app_url}/billing."]
        else:
            continue
        body = "\n\n".join([f"Hi {user.name or 'there'},", *lines, "Keyset"])
        try:
            if dry_run:
                print(f"[dry run] trial notice ({notice}) to {user.email}")
                continue
            send(new_message(user.email, subject, body))
        except Exception as exc:
            logging.getLogger(__name__).exception("Trial notice failed for user %s", user.id)
            if failures is not None:
                failures.append(f"user {user.id} trial notice: {type(exc).__name__}")
            continue
        user.trial_notice = notice
        session.add(user)
        session.commit()
        sent += 1
    return sent


def start_missing_trials(session: Session, today: date) -> None:
    """When payments are first switched on, existing accounts get their trial from that day."""
    if not billing.enabled():
        return
    changed = False
    for user in session.exec(select(User).where(User.trial_ends_on == None)).all():  # noqa: E711
        changed |= start_trial_if_needed(user, today)
        session.add(user)
    if changed:
        session.commit()
