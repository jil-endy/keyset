"""Password hashing and the logged-in-user dependency.

Uses scrypt from the standard library, so no extra crypto dependency is needed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import date

from fastapi import Depends, Request
from sqlmodel import Session

from app.db import get_session
from app.models import User

_N, _R, _P = 2**14, 8, 1  # scrypt cost parameters


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    salt = base64.b64decode(salt_b64)
    expected = base64.b64decode(digest_b64)
    actual = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P)
    return hmac.compare_digest(actual, expected)


class LoginRequired(Exception):
    """Raised when a page needs a logged-in landlord; handled by redirecting to /login."""


def start_session(request: Request, user: User) -> None:
    """Log the landlord in with a fresh session (stops session fixation)."""
    request.session.clear()
    request.session["user_id"] = user.id
    request.session["epoch"] = user.session_epoch or 0


def end_all_sessions(user: User) -> None:
    """Make every existing login cookie for this landlord stop working."""
    user.session_epoch = (user.session_epoch or 0) + 1


COMMON_PASSWORDS = {
    "password12", "password123", "1234567890", "0123456789", "qwertyuiop", "1q2w3e4r5t", "iloveyou12",
    "passw0rd12", "letmein123", "welcome123", "abcdefghij", "1111111111", "qwerty1234", "landlord123",
    "landlordops", "keyset1234", "football12", "monkey1234", "sunshine12", "princess12", "password1!",
}


def password_problem(password: str, email: str = "") -> str | None:
    """Plain-English reason a new password is too weak, or None. Follows NCSC advice: length, not symbols."""
    if len(password) < 10:
        return "Use a password of at least 10 characters."
    if len(password) > 200:
        return "Use a password of 200 characters or fewer."
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS or len(set(lowered)) <= 2 or (email and lowered == email.lower()):
        return "That password is too easy to guess. Try three random words, like \"teapot-river-cloud\"."
    return None


def current_user(request: Request, session: Session = Depends(get_session)) -> User:
    user_id = request.session.get("user_id")
    user = session.get(User, user_id) if user_id else None
    if user is not None and request.session.get("epoch", 0) != (user.session_epoch or 0):
        user = None  # logged out elsewhere, or the password was reset
    if user is None:
        request.session.pop("user_id", None)
        raise LoginRequired()
    today = date.today()
    from app.access import start_trial_if_needed

    if user.last_seen_on != today or (user.trial_ends_on is None and start_trial_if_needed(user, today)):
        user.last_seen_on = today  # one small write a day, for the owner dashboard's "last active"
        session.add(user)
        session.commit()
    return user
