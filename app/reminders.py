"""Daily email reminders for upcoming and expired certificates.

Run once a day, for example from cron or AWS EventBridge Scheduler:

    python -m app.reminders            # send
    python -m app.reminders --dry-run  # print what would be sent

Choose how emails are sent with EMAIL_BACKEND:
    console (default)  print to the terminal, for local testing
    smtp               SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, EMAIL_FROM
    ses                AWS SES (needs boto3 and AWS credentials), EMAIL_FROM, AWS_REGION
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

from sqlmodel import Session, select

from app.compliance import property_checks
from app.mailer import send
from app.models import User
from app.rules import CERT_LABELS, Status
from app.tenancy import REMINDER_DAYS as TENANCY_REMINDER_DAYS
from app.tenancy import legal_checks

# Send on these days before expiry (0 = the day it expires). One email per day at most.
# A day the job missed is caught up the next time it runs.
REMINDER_DAYS = (60, 30, 7, 0)


@dataclass(frozen=True)
class Reminder:
    address: str
    label: str
    expiry: date
    days_left: int
    deadline_word: str = "expires"  # "is due" for tenancy deadlines


def reminders_for_user(user: User, today: date) -> list[Reminder]:
    """Certificates that reached a reminder milestone today, or on a day the job missed."""
    since = user.reminded_through or today - timedelta(days=1)
    due = []
    for prop in user.properties:
        for check in property_checks(prop, today=today):
            if check.expiry is None or check.status is Status.FAILS_STANDARD:
                continue
            days_left = (check.expiry - today).days
            milestones = (check.expiry - timedelta(days=days) for days in REMINDER_DAYS)
            if any(since < day <= today for day in milestones):
                due.append(Reminder(prop.address, CERT_LABELS[check.cert_type], check.expiry, days_left))
        for check in legal_checks(prop, today=today):
            if check.due is None or check.status is Status.FAILS_STANDARD:
                continue
            milestones = (check.due - timedelta(days=days) for days in TENANCY_REMINDER_DAYS.get(check.key, ()))
            if any(since < day <= today for day in milestones):
                due.append(Reminder(prop.address, check.label, check.due, (check.due - today).days, check.deadline_word))
    return sorted(due, key=lambda r: r.days_left)


def _when(reminder: Reminder) -> str:
    days = reminder.days_left
    word = reminder.deadline_word
    if days == 0:
        return f"{word} today"
    count = f"{abs(days)} day{'' if abs(days) == 1 else 's'}"
    if days > 0:
        return f"{word} in {count}"
    return f"expired {count} ago" if word == "expires" else f"was due {count} ago"


def build_email(user: User, reminders: list[Reminder], app_url: str) -> EmailMessage:
    soonest = reminders[0]
    if soonest.days_left == 0:
        subject = f"{'Expires' if soonest.deadline_word == 'expires' else 'Due'} today: {soonest.label} at {soonest.address}"
    else:
        subject = f"{soonest.label} at {soonest.address} {_when(soonest)}"
    if len(reminders) > 1:
        subject += f" (+{len(reminders) - 1} more)"

    lines = [f"Hi {user.name or 'there'},", "", "These need your attention:", ""]
    for r in reminders:
        lines.append(f"- {r.label}, {r.address}: {_when(r)} ({r.expiry:%d %b %Y})")
    lines += [
        "",
        "Book any renewals now, then update Keyset so your records stay ready "
        "for the national landlord register.",
        "",
        app_url,
        "",
        "You can turn these emails off in Settings.",
    ]

    msg = EmailMessage()
    msg["Subject"] = " ".join(subject.split())  # email headers can't contain line breaks
    msg["From"] = os.getenv("EMAIL_FROM", "reminders@keyset.local")
    msg["To"] = user.email
    msg.set_content("\n".join(lines))
    return msg


def digest_due(user: User, today: date) -> bool:
    """Once a month: the first run on or after the 1st, unless turned off."""
    from app.access import can_edit

    if user.digest_enabled is False or user.is_demo or not can_edit(user, today):
        return False
    last = user.last_digest_on
    return last is None or (last.year, last.month) < (today.year, today.month)


def build_digest(user: User, items: list, app_url: str, today: date) -> EmailMessage:
    urgent = sum(1 for i in items if i.group == "now")
    subject = f"Your rentals in {today:%B}: {len(items)} thing{'' if len(items) == 1 else 's'} to do"
    if urgent:
        subject += f", {urgent} urgent"
    lines = [f"Hi {user.name or 'there'},", "", f"Here's your action plan for {today:%B %Y}.", ""]
    for heading, group in (("Do now", "now"), ("Coming up in the next 30 days", "soon"), ("Details to add", "details")):
        chosen = [i for i in items if i.group == group]
        if chosen:
            lines += [heading + ":"]
            lines += [f"- {i.label}, {i.address}: {i.detail}" for i in chosen[:8]]
            if len(chosen) > 8:
                lines.append(f"- and {len(chosen) - 8} more")
            lines.append("")
    lines += [f"See the full plan: {app_url.rstrip('/')}/plan", "",
              "You can turn this monthly email off in Settings."]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.getenv("EMAIL_FROM", "reminders@keyset.local")
    msg["To"] = user.email
    msg.set_content("\n".join(lines))
    return msg


def send_digests(session: Session, today: date, app_url: str, dry_run: bool = False,
                 failures: list[str] | None = None) -> int:
    from app.plan import action_plan  # imported here to avoid a circular import at start-up

    sent = 0
    for user in session.exec(select(User)).all():
        if not digest_due(user, today):
            continue
        items = action_plan(list(user.properties), today)
        if items:
            try:
                msg = build_digest(user, items, app_url, today)
                if dry_run:
                    print(f"[dry run] {msg['To']}: {msg['Subject']}")
                    continue
                send(msg)
                sent += 1
            except Exception as exc:
                logging.getLogger(__name__).exception("Digest email failed for user %s", user.id)
                if failures is not None:
                    failures.append(f"digest user {user.id}: {type(exc).__name__}")
                continue  # try again on the next run
        if not dry_run:
            user.last_digest_on = today
            session.add(user)
            session.commit()
    return sent


def run(session: Session, today: date | None = None, dry_run: bool = False,
        failures: list[str] | None = None) -> int:
    """Send today's reminders. Returns the number of emails sent (or that would be sent).

    A failed email is logged, added to `failures` and retried on the next run; the rest still go out.
    """
    today = today or date.today()
    app_url = os.getenv("APP_URL", "http://127.0.0.1:8000")
    sent = 0
    from app.access import can_edit

    for user in session.exec(select(User).where(User.reminders_enabled == True)).all():  # noqa: E712
        reminders = reminders_for_user(user, today) if can_edit(user, today) else []  # trial over and no plan
        if reminders:
            try:
                msg = build_email(user, reminders, app_url)
                if dry_run:
                    print(f"[dry run] {msg['To']}: {msg['Subject']}")
                else:
                    send(msg)
            except Exception as exc:
                logging.getLogger(__name__).exception("Reminder email failed for user %s", user.id)
                if failures is not None:
                    failures.append(f"user {user.id}: {type(exc).__name__}")
                # Remember where we got to, so this milestone is still due next time.
                handled = user.reminded_through or today - timedelta(days=1)
            else:
                sent += 1
                handled = today
        else:
            handled = today
        if not dry_run and (user.reminded_through is None or handled > user.reminded_through):
            user.reminded_through = handled
            session.add(user)
            session.commit()
    return sent


def send_rent_alerts(session: Session, today: date, app_url: str, dry_run: bool = False,
                     failures: list[str] | None = None) -> int:
    """Email once when a tenant falls a full payment behind."""
    from app.models import Property
    from app.access import can_edit
    from app.rent import alert_level, position

    sent = 0
    for prop in session.exec(select(Property).where(Property.tenancy_start != None)).all():  # noqa: E711
        level = alert_level(prop, today)
        previous = prop.arrears_alert_level or 0
        user = prop.owner
        if level > previous and user and user.reminders_enabled and not user.is_demo and can_edit(user, today):
            pos = position(prop, today)
            subject = f"Rent is overdue at {prop.address}"
            body = "\n\n".join([f"Hi {user.name or 'there'},",
                                 f"{prop.address} is £{pos.arrears:,.2f} behind on rent.",
                                 "It's often worth a friendly check-in with your tenant first: they may already be "
                                 "sorting it out.",
                                 f"See the rent statement: {app_url.rstrip('/')}/properties/{prop.id}/rent",
                                 "You can turn reminder emails off in Settings."])
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = subject, os.getenv("EMAIL_FROM", "reminders@keyset.local"), user.email
            msg.set_content(body)
            if dry_run:
                print(f"[dry run] {user.email}: {subject}")
                continue
            try:
                send(msg)
                sent += 1
            except Exception as exc:
                logging.getLogger(__name__).exception("Rent alert failed for property %s", prop.id)
                if failures is not None:
                    failures.append(f"rent alert property {prop.id}: {type(exc).__name__}")
                continue  # try again on the next run
        if not dry_run and level != previous:
            prop.arrears_alert_level = level
            session.add(prop)
            session.commit()
    return sent


def prune_old_records(session: Session, now: datetime | None = None) -> None:
    """Keep only what the privacy notice says: owner-page access log 2 years, handled Stripe event ids 90 days."""
    from app.models import AdminAccessLog, ProcessedStripeEvent

    now = now or datetime.now(timezone.utc)
    for model, days in ((AdminAccessLog, 730), (ProcessedStripeEvent, 90)):
        for row in session.exec(select(model).where(model.created_at < now - timedelta(days=days))).all():
            session.delete(row)
    session.commit()


def run_all(session: Session, today: date | None = None, dry_run: bool = False) -> tuple[dict, list[str]]:
    """Everything the daily job does. Used by the command line and by the cron URL on the web service."""
    from pathlib import Path

    from app.billing import send_reminders
    from app.demo import cleanup_demos

    from app.access import send_trial_notices, start_missing_trials

    today = today or date.today()
    failures: list[str] = []
    start_missing_trials(session, today)
    counts = {"reminders": run(session, today=today, dry_run=dry_run, failures=failures)}
    cleanup_demos(session, Path(os.getenv("UPLOAD_DIR", "./uploads")))
    prune_old_records(session)
    app_url = os.getenv("APP_URL", "http://127.0.0.1:8000")
    counts["digests"] = send_digests(session, today, app_url, dry_run=dry_run, failures=failures)
    counts["rent_alerts"] = send_rent_alerts(session, today, app_url, dry_run=dry_run, failures=failures)
    counts["renewals"] = send_reminders(session, today, app_url, dry_run=dry_run)
    counts["trial_notices"] = send_trial_notices(session, today, app_url, dry_run=dry_run, failures=failures)
    return counts, failures


def main() -> None:
    parser = argparse.ArgumentParser(description="Send today's reminders and, once a month, the action-plan digest.")
    parser.add_argument("--dry-run", action="store_true", help="print instead of sending")
    args = parser.parse_args()

    from app.db import engine, init_db

    init_db()
    with Session(engine) as session:
        c, failures = run_all(session, dry_run=args.dry_run)
    print(f"{c['reminders']} reminder email(s), {c['digests']} monthly digest(s), {c['rent_alerts']} rent alert(s) "
          f"and {c['renewals']} renewal notice(s) {'would be ' if args.dry_run else ''}sent.")
    if failures:
        sys.exit(f"{len(failures)} reminder email(s) failed and will be retried on the next run.")


if __name__ == "__main__":
    main()
