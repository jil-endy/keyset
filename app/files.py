"""Work out what an uploaded file really is from its content, not its name."""

from __future__ import annotations


def detect_file(data: bytes) -> tuple[str, str] | None:
    """Return (media type, extension) for a supported certificate file, else None."""
    if b"%PDF-" in data[:1024]:
        return "application/pdf", ".pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None
