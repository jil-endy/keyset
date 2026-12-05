"""Send emails through the backend chosen by EMAIL_BACKEND (console, smtp or ses)."""

from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage

SMTP_TIMEOUT = 20  # seconds


def new_message(to: str, subject: str, body: str, reply_to: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.getenv("EMAIL_FROM", "reminders@keyset.local")
    msg["To"] = to
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)
    return msg


def attach(msg: EmailMessage, data: bytes, filename: str, media_type: str) -> None:
    maintype, _, subtype = media_type.partition("/")
    msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream", filename=filename)


def body_text(msg: EmailMessage) -> str:
    part = msg.get_body(("plain",)) if msg.is_multipart() else msg
    return part.get_content() if part is not None else ""


def send(msg: EmailMessage) -> None:
    backend = os.getenv("EMAIL_BACKEND", "console")
    if backend == "console":
        files = [p.get_filename() for p in msg.iter_attachments()] if msg.is_multipart() else []
        extra = f"\n[attachments: {', '.join(files)}]" if files else ""
        print(f"--- email to {msg['To']} ---\nSubject: {msg['Subject']}\n\n{body_text(msg)}{extra}")
    elif backend == "smtp":
        _send_smtp(msg)
    elif backend == "ses":
        import boto3  # optional dependency, only needed on AWS

        boto3.client("ses", region_name=os.getenv("AWS_REGION", "eu-west-2")).send_raw_email(
            Source=msg["From"],
            Destinations=[a.strip() for a in msg["To"].split(",") if a.strip()],
            RawMessage={"Data": msg.as_bytes()},
        )
    else:
        raise ValueError(f"Unknown EMAIL_BACKEND: {backend}")


def _send_smtp(msg: EmailMessage) -> None:
    """SMTP_TLS: starttls (port 587, default), ssl (port 465) or none (local testing only).

    The server's certificate is always checked, so reset links can't be read in transit,
    and a timeout stops a stuck mail server from freezing the page that sent the email.
    """
    host = os.environ["SMTP_HOST"]
    mode = os.getenv("SMTP_TLS", "starttls").lower()
    if mode not in ("starttls", "ssl", "none"):
        raise ValueError(f"Unknown SMTP_TLS: {mode}")
    port = int(os.getenv("SMTP_PORT", "465" if mode == "ssl" else "587"))
    context = ssl.create_default_context()
    if mode == "ssl":
        smtp = smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT, context=context)
    else:
        smtp = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT)
    with smtp:
        if mode == "starttls":
            smtp.starttls(context=context)
        if os.getenv("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(msg)
