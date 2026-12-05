"""Settings that must be safe before the app may start."""

from __future__ import annotations

import logging
import os
import secrets

MIN_SECRET_LENGTH = 32


def session_secret() -> str:
    """The key that signs login cookies. Never falls back to a value someone could know."""
    key = os.getenv("SECRET_KEY", "").strip()
    if not key:
        logging.getLogger("uvicorn.error").warning(
            "SECRET_KEY is not set: using a temporary key, so everyone is logged out when the server restarts."
        )
        return secrets.token_urlsafe(48)
    if len(key) < MIN_SECRET_LENGTH:
        raise RuntimeError(
            f"SECRET_KEY must be at least {MIN_SECRET_LENGTH} random characters. Generate one with: "
            'python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    return key
