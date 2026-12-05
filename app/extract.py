"""Pull certificate details out of uploaded PDFs and photos.

Two paths:
1. AI (Claude) when ANTHROPIC_API_KEY is set: reads PDFs and photos.
2. Text rules as an offline fallback: reads PDFs that contain real text.

Every result is a draft. A person approves it before it counts.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime

from app.rules import EPC_RATINGS, CertType

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], start=1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})

DATE_PATTERN = (
    r"(\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}"  # 12/03/2026
    r"|\d{4}-\d{2}-\d{2}"  # 2026-03-12
    r"|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}\.?\s+\d{4})"  # 12 March 2026
)

ISSUE_LABELS = [
    "date of inspection", "inspection date", "date of assessment",
    "date of certificate", "date of issue", "issue date", "inspected on", "date issued",
]
EXPIRY_LABELS = [
    "valid until", "expiry date", "expires", "next inspection due", "next inspection date",
    "recommended date for next inspection", "next inspection", "next check due",
]


@dataclass
class Extraction:
    cert_type: CertType | None = None
    issue_date: date | None = None
    expiry_date: date | None = None
    epc_rating: str | None = None
    outcome: str | None = None  # EICR result: satisfactory | unsatisfactory
    reference: str | None = None
    property_address: str | None = None
    method: str = "none"  # ai | text_rules | none
    notes: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["cert_type"] = self.cert_type.value if self.cert_type else None
        for k in ("issue_date", "expiry_date"):
            d[k] = d[k].isoformat() if d[k] else None
        return d


# ---------- date parsing ----------

def parse_date(text: str) -> date | None:
    text = text.strip().rstrip(".,")
    m = re.fullmatch(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})", text)
    if m:  # UK order: day/month/year
        d, mo, y = (int(x) for x in m.groups())
        y = y + 2000 if y < 100 else y
        return _safe_date(y, mo, d)
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        return _safe_date(y, mo, d)
    m = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?\s+(\d{4})", text)
    if m:
        d, mon, y = m.groups()
        mo = MONTHS.get(mon.lower()) or MONTHS.get(mon.lower()[:3])
        if mo:
            return _safe_date(int(y), mo, int(d))
    return None


def _safe_date(y: int, mo: int, d: int) -> date | None:
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def _date_after_label(text: str, labels: list[str]) -> date | None:
    lower = text.lower()
    for label in labels:
        for m in re.finditer(re.escape(label), lower):
            window = text[m.end(): m.end() + 60]
            found = re.search(DATE_PATTERN, window)
            if found:
                parsed = parse_date(found.group(0))
                if parsed:
                    return parsed
    return None


# ---------- text rules (offline fallback) ----------

def detect_type(text: str) -> CertType | None:
    lower = text.lower()
    if "gas safety" in lower or "cp12" in lower or "gas safe register" in lower:
        return CertType.GAS_SAFETY
    if "electrical installation condition report" in lower or "eicr" in lower:
        return CertType.EICR
    if "energy performance certificate" in lower or "energy efficiency rating" in lower:
        return CertType.EPC
    return None


REFERENCE_PATTERN = re.compile(
    r"(?:\b(?:certificate|report|record)\s*(?:number|no\b\.?|ref(?:erence)?\b\.?)\s*(?:number|no\b\.?)?\s*[:#]?"
    r"|\breference\s*(?:number|no\b\.?)?\s*[:#]"
    r"|\b(?:certificate|report)\s*[:#])"
    r"\s*(?=[A-Z0-9\-/]*\d)([A-Z0-9][A-Z0-9\-/]{4,})",  # must contain a digit, so ordinary words never match
    re.IGNORECASE,
)


def detect_outcome(text: str) -> str | None:
    """The EICR result, or None unless the report clearly says one thing."""
    lower = re.sub(r"\bnot\s+satisfactory\b", "unsatisfactory", text.lower())
    failed = re.search(r"\bunsatisfactory\b", lower) is not None
    passed = re.search(r"\bsatisfactory\b", lower) is not None
    if failed == passed:  # neither, or a blank form that prints both options
        return None
    return "unsatisfactory" if failed else "satisfactory"


def extract_from_text(text: str) -> Extraction:
    result = Extraction(method="text_rules")
    result.cert_type = detect_type(text)
    result.issue_date = _date_after_label(text, ISSUE_LABELS)
    result.expiry_date = _date_after_label(text, EXPIRY_LABELS)

    if result.cert_type is CertType.EPC:
        m = re.search(
            r"(?:current\s+)?(?:energy\s+)?(?:efficiency\s+)?rating\s*(?:is|:)?\s*([A-G])\b",
            text, re.IGNORECASE,
        )
        if m:
            result.epc_rating = m.group(1).upper()

    if result.cert_type is CertType.EICR:
        result.outcome = detect_outcome(text)

    ref = REFERENCE_PATTERN.search(text)
    if ref:
        result.reference = ref.group(1)

    result.property_address = find_address(text)
    if not result.cert_type:
        result.notes = "We couldn't tell which certificate this is. Please choose the type."
    return result


UK_POSTCODE = re.compile(r"\b([A-Z]{1,2}[0-9][A-Z0-9]?)\s*([0-9][A-Z]{2})\b")
ADDRESS_LABEL = re.compile(
    r"^\s*(?:property|premises|installation|site|dwelling|inspection)?\s*(?:address|property)"
    r"(?:\s+of\s+(?:property|premises|installation))?\s*[:\-]\s*", re.IGNORECASE)


def find_address(text: str) -> str | None:
    """The inspected property's address: a labelled line ending in a UK postcode, else the first line with one."""
    candidates = []
    for line in text.splitlines():
        if not UK_POSTCODE.search(line.upper()):
            continue
        labelled = ADDRESS_LABEL.match(line)
        cleaned = line[labelled.end():] if labelled else line
        cleaned = " ".join(cleaned.split()).strip(" ,")
        if 8 <= len(cleaned) <= 200:
            candidates.append((0 if labelled else 1, cleaned))
    return min(candidates)[1] if candidates else None


def split_address(address: str | None) -> tuple[str, str]:
    """'14 Elm Road, London NW4 3AB' -> ('14 Elm Road, London', 'NW4 3AB')."""
    if not address:
        return "", ""
    m = None
    for m in UK_POSTCODE.finditer(address.upper()):
        pass
    if not m:
        return address.strip(" ,"), ""
    street = (address[:m.start()] + address[m.end():]).strip(" ,")
    return " ".join(street.split()).rstrip(","), f"{m.group(1)} {m.group(2)}"


def pdf_text(data: bytes) -> str:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages)


# ---------- AI path ----------

AI_PROMPT = """You are reading a UK landlord safety certificate.
Return ONLY a JSON object with these keys:
"cert_type": one of "gas_safety", "eicr", "epc", or null if unsure,
"issue_date": inspection/assessment/issue date as YYYY-MM-DD or null,
"expiry_date": the stated expiry or next-inspection-due date as YYYY-MM-DD, or null if not printed,
"epc_rating": the current energy rating letter A-G for EPCs, else null,
"outcome": for EICRs only, the overall assessment as "satisfactory" or "unsatisfactory", else null,
"reference": the certificate or report number, or null,
"property_address": the address of the property inspected, or null.
UK dates are day/month/year. Do not guess: use null for anything not printed."""


def _ai_extract(data: bytes, media_type: str) -> Extraction:
    import anthropic

    client = anthropic.Anthropic(timeout=60, max_retries=1)
    encoded = base64.standard_b64encode(data).decode()
    if media_type == "application/pdf":
        block = {"type": "document", "source": {"type": "base64", "media_type": media_type, "data": encoded}}
    else:
        block = {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": encoded}}

    message = client.messages.create(
        model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
        max_tokens=500,
        messages=[{"role": "user", "content": [block, {"type": "text", "text": AI_PROMPT}]}],
    )
    raw = "".join(b.text for b in message.content if getattr(b, "type", "") == "text")
    return parse_ai_json(raw)


def parse_ai_json(raw: str) -> Extraction:
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return Extraction(method="ai", notes="The AI did not return readable data.")
    data = json.loads(match.group(0))

    def to_date(v):
        if not v:
            return None
        try:
            return datetime.strptime(v, "%Y-%m-%d").date()
        except ValueError:
            return None

    cert_type = data.get("cert_type")
    rating = str(data.get("epc_rating") or "").strip().upper()
    outcome = str(data.get("outcome") or "").strip().lower()
    return Extraction(
        cert_type=CertType(cert_type) if cert_type in {c.value for c in CertType} else None,
        issue_date=to_date(data.get("issue_date")),
        expiry_date=to_date(data.get("expiry_date")),
        epc_rating=rating if rating in EPC_RATINGS else None,
        outcome=outcome if outcome in ("satisfactory", "unsatisfactory") else None,
        reference=data.get("reference"),
        property_address=data.get("property_address"),
        method="ai",
    )


# ---------- entry point ----------

def extract(data: bytes, media_type: str) -> Extraction:
    """Extract certificate details, preferring AI and falling back to text rules."""
    # Notes are shown to landlords, so they stay in plain words; technical detail goes to the log.
    log = logging.getLogger(__name__)
    fallback_note = ""
    if os.getenv("ANTHROPIC_API_KEY"):
        try:
            return _ai_extract(data, media_type)
        except Exception:  # fall back rather than fail the upload
            log.warning("AI extraction failed; falling back to text rules", exc_info=True)
            fallback_note = "Automatic reading didn't work this time, so some details may be missing."
    else:
        log.info("ANTHROPIC_API_KEY not set; using offline text rules")

    if media_type == "application/pdf":
        try:
            result = extract_from_text(pdf_text(data))
        except Exception:  # damaged or password-protected PDFs raise many different errors
            result = Extraction(notes="We couldn't read this PDF. Please enter the details by hand.")
    else:
        result = Extraction(notes="We can't read photos yet. Please copy the details from the certificate by hand.")
    result.notes = " ".join(n for n in (fallback_note, result.notes) if n)
    return result
