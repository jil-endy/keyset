"""Read tenancy documents (tenancy agreements, deposit certificates, prescribed information, HMO licences)
and suggest values for the tenancy form. Nothing is saved until the landlord checks and saves the form.

Uses Claude when ANTHROPIC_API_KEY is set, otherwise simple text rules for PDFs.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from app.extract import DATE_PATTERN, _date_after_label, parse_date, pdf_text

log = logging.getLogger(__name__)

DOC_TYPES = {
    "tenancy_agreement": "tenancy agreement",
    "deposit_certificate": "deposit protection certificate",
    "prescribed_information": "prescribed information",
    "hmo_licence": "HMO licence",
}


@dataclass
class TenancyFacts:
    doc_type: str | None = None
    tenancy_start: date | None = None
    tenants: list[str] = field(default_factory=list)
    rent_amount_gbp: float | None = None
    rent_frequency: str | None = None
    deposit_amount_gbp: float | None = None
    deposit_received_on: date | None = None
    deposit_protected_on: date | None = None
    deposit_scheme: str | None = None
    prescribed_info_on: date | None = None
    hmo_licence_number: str | None = None
    hmo_licence_expiry: date | None = None
    method: str = "text_rules"
    notes: str = ""

    def suggestions(self) -> dict:
        """Only the fields we found, as strings ready for the form."""
        out = {}
        for key in ("tenancy_start", "deposit_received_on", "deposit_protected_on", "prescribed_info_on",
                    "hmo_licence_expiry"):
            if getattr(self, key):
                out[key] = getattr(self, key).isoformat()
        if self.deposit_amount_gbp:
            out["deposit_amount_gbp"] = f"{self.deposit_amount_gbp:.2f}"
        if self.deposit_scheme:
            out["deposit_scheme"] = self.deposit_scheme
        if self.hmo_licence_number:
            out["hmo_licence_number"] = self.hmo_licence_number
            out["hmo_licence_required"] = True
        return out


# ---------- text rules ----------

def _money_after(text: str, labels: list[str]) -> float | None:
    lower = text.lower()
    for label in labels:
        for m in re.finditer(re.escape(label), lower):
            found = re.search(r"£\s?([\d,]+(?:\.\d{2})?)", text[m.end(): m.end() + 80])
            if found:
                try:
                    return float(found.group(1).replace(",", ""))
                except ValueError:
                    continue
    return None


def detect_doc_type(text: str) -> str | None:
    lower = text.lower()
    if "house in multiple occupation" in lower or "hmo licence" in lower or "hmo license" in lower:
        return "hmo_licence"
    if "prescribed information" in lower:
        return "prescribed_information"
    if "deposit protection certificate" in lower or ("certificate" in lower and "deposit" in lower and "protected" in lower):
        return "deposit_certificate"
    if "tenancy agreement" in lower or "assured periodic tenancy" in lower or "written statement of terms" in lower:
        return "tenancy_agreement"
    return None


def detect_scheme(text: str) -> str | None:
    lower = text.lower()
    if "deposit protection service" in lower or re.search(r"\bdps\b", lower):
        return "dps"
    if "mydeposits" in lower or "my deposits" in lower:
        return "mydeposits"
    if "tenancy deposit scheme" in lower or re.search(r"\btds\b", lower):
        return "tds"
    return None


def facts_from_text(text: str) -> TenancyFacts:
    facts = TenancyFacts(method="text_rules")
    facts.doc_type = detect_doc_type(text)
    facts.deposit_scheme = detect_scheme(text)
    facts.tenancy_start = _date_after_label(text, ["tenancy start date", "start date", "commencement date",
                                                   "tenancy begins on", "starting on", "term commences"])
    facts.deposit_amount_gbp = _money_after(text, ["deposit amount", "deposit of", "deposit:", "deposit"])
    facts.deposit_received_on = _date_after_label(text, ["deposit received", "date deposit received",
                                                         "date the deposit was received", "received on"])
    facts.deposit_protected_on = _date_after_label(text, ["date protected", "protected on", "date of protection",
                                                          "protection start date", "deposit protected"])
    if facts.doc_type == "prescribed_information":
        facts.prescribed_info_on = _date_after_label(text, ["date served", "served on", "date given", "dated"])
    if facts.doc_type == "hmo_licence":
        m = re.search(r"licen[cs]e\s*(?:number|no\.?|ref(?:erence)?)\s*[:#]?\s*([A-Z0-9][A-Z0-9\-/]{3,})", text, re.I)
        if m and re.search(r"\d", m.group(1)):
            facts.hmo_licence_number = m.group(1)
        facts.hmo_licence_expiry = _date_after_label(text, ["expiry date", "expires on", "valid until",
                                                            "licence expires", "end date"])
    m = re.search(r"tenants?\s*(?:names?|\(s\))?\s*[:\-]\s*([A-Z][^\n]{2,80})", text, re.I)
    if m:
        names = re.split(r",| and |&", m.group(1))
        facts.tenants = [n.strip(" .") for n in names if 2 < len(n.strip()) <= 60][:6]
    if not facts.doc_type:
        facts.notes = "We couldn't tell what kind of document this is, so check every field."
    return facts


# ---------- AI ----------

AI_PROMPT = """You are reading a document a landlord in England uploaded about one of their tenancies.
Return ONLY a JSON object with these keys (null when not printed; never guess):
"doc_type": one of "tenancy_agreement", "deposit_certificate", "prescribed_information", "hmo_licence", or null,
"tenancy_start": YYYY-MM-DD,
"tenants": list of tenant full names (empty list if none),
"rent_amount_gbp": number,
"rent_frequency": "monthly", "weekly" or "four_weekly",
"deposit_amount_gbp": number,
"deposit_received_on": YYYY-MM-DD,
"deposit_protected_on": YYYY-MM-DD,
"deposit_scheme": "dps", "mydeposits" or "tds",
"prescribed_info_on": YYYY-MM-DD, the date the prescribed information was given to the tenant,
"hmo_licence_number": string,
"hmo_licence_expiry": YYYY-MM-DD.
UK dates are day/month/year."""


def parse_ai_facts(raw: str) -> TenancyFacts:
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return TenancyFacts(method="ai", notes="The AI didn't return readable details.")
    data = json.loads(match.group(0))

    def d(key):
        try:
            return datetime.strptime(str(data.get(key) or ""), "%Y-%m-%d").date()
        except ValueError:
            return None

    def money(key):
        try:
            value = float(data.get(key)) if data.get(key) is not None else None
        except (TypeError, ValueError):
            return None
        return value if value and 0 < value < 1_000_000 else None

    doc_type = data.get("doc_type") if data.get("doc_type") in DOC_TYPES else None
    scheme = data.get("deposit_scheme") if data.get("deposit_scheme") in ("dps", "mydeposits", "tds") else None
    freq = data.get("rent_frequency") if data.get("rent_frequency") in ("monthly", "weekly", "four_weekly") else None
    tenants = [str(t).strip()[:60] for t in (data.get("tenants") or []) if str(t).strip()][:6]
    number = str(data.get("hmo_licence_number") or "").strip()[:60] or None
    return TenancyFacts(doc_type=doc_type, tenancy_start=d("tenancy_start"), tenants=tenants,
                        rent_amount_gbp=money("rent_amount_gbp"), rent_frequency=freq,
                        deposit_amount_gbp=money("deposit_amount_gbp"), deposit_received_on=d("deposit_received_on"),
                        deposit_protected_on=d("deposit_protected_on"), deposit_scheme=scheme,
                        prescribed_info_on=d("prescribed_info_on"), hmo_licence_number=number,
                        hmo_licence_expiry=d("hmo_licence_expiry"), method="ai")


def _ai_facts(data: bytes, media_type: str) -> TenancyFacts:
    import anthropic

    kind = "document" if media_type == "application/pdf" else "image"
    block = {"type": kind, "source": {"type": "base64", "media_type": media_type,
                                      "data": base64.standard_b64encode(data).decode()}}
    client = anthropic.Anthropic(timeout=90, max_retries=1)
    reply = client.messages.create(model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"), max_tokens=600,
                                   messages=[{"role": "user", "content": [block, {"type": "text", "text": AI_PROMPT}]}])
    return parse_ai_facts("".join(b.text for b in reply.content if getattr(b, "type", "") == "text"))


def read_tenancy_document(data: bytes, media_type: str) -> TenancyFacts:
    fallback = ""
    if os.getenv("ANTHROPIC_API_KEY"):
        try:
            return _ai_facts(data, media_type)
        except Exception:
            log.warning("AI document reading failed; falling back to text rules", exc_info=True)
            fallback = "Automatic reading didn't work this time, so some details may be missing. "
    if media_type != "application/pdf":
        return TenancyFacts(notes=fallback + "We can't read photos without the AI switched on. Please type the details in.")
    try:
        facts = facts_from_text(pdf_text(data))
    except Exception:
        return TenancyFacts(notes="We couldn't read this PDF. Please type the details in.")
    facts.notes = (fallback + facts.notes).strip()
    return facts


__all__ = ["DATE_PATTERN", "DOC_TYPES", "TenancyFacts", "parse_date", "read_tenancy_document"]
