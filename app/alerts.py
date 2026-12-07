"""Tell the owner straight away when something goes wrong, so problems are fixed before landlords complain.

Alerts go by email to ALERT_EMAIL, or to the ADMIN_EMAILS if that isn't set. The same alert is sent at most
once an hour, so a failing page can't flood the inbox. An alert never breaks the page or job that raised it.
"""

from __future__ import annotations

import logging
import os
import time

from app.mailer import new_message, send

THROTTLE_SECONDS = 3600
_last_sent: dict[str, float] = {}
log = logging.getLogger(__name__)


def recipients() -> list[str]:
    raw = os.getenv("ALERT_EMAIL") or os.getenv("ADMIN_EMAILS", "")
    return [e.strip() for e in raw.split(",") if e.strip()]


def alert_owner(subject: str, body: str, key: str | None = None) -> bool:
    """Email the owner. Returns True if an email was sent (False when throttled or no address is set)."""
    log.error("ALERT: %s\n%s", subject, body)
    key = key or subject
    now = time.monotonic()
    if now - _last_sent.get(key, -THROTTLE_SECONDS * 2) < THROTTLE_SECONDS:
        return False
    to = recipients()
    if not to:
        return False
    _last_sent[key] = now
    try:
        send(new_message(", ".join(to), f"[Keyset alert] {subject}", body[:8000]))
        return True
    except Exception:  # the alert itself must never take anything down
        log.exception("Couldn't send the owner alert")
        return False
