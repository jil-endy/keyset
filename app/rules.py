"""Compliance rules for private landlords in England.

These encode the validity periods most landlords need to track. They are
record-keeping aids, not legal advice: always check current GOV.UK guidance.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from enum import Enum


class CertType(str, Enum):
    GAS_SAFETY = "gas_safety"
    EICR = "eicr"
    EPC = "epc"


CERT_LABELS = {
    CertType.GAS_SAFETY: "Gas safety record (CP12)",
    CertType.EICR: "Electrical safety report (EICR)",
    CertType.EPC: "Energy Performance Certificate (EPC)",
}

# Default validity when a certificate does not state its own expiry date.
VALIDITY_YEARS = {
    CertType.GAS_SAFETY: 1,
    CertType.EICR: 5,
    CertType.EPC: 10,
}

# Minimum Energy Efficiency Standard: EPC rating must be E or better to let.
EPC_RATINGS = {"A", "B", "C", "D", "E", "F", "G"}
LETTABLE_EPC_RATINGS = {"A", "B", "C", "D", "E"}

# EICR overall result. "Remedied" = unsatisfactory, but the required work has since been done.
EICR_OUTCOMES = {
    "satisfactory": "Satisfactory",
    "unsatisfactory": "Unsatisfactory",
    "remedied": "Unsatisfactory, but the required work has been done",
}
PASSING_EICR_OUTCOMES = {"satisfactory", "remedied"}

DUE_SOON_DAYS = 60

# PRS Database ("Register your rental property") annual fee per property.
PRS_DATABASE_FEE_GBP = 65


class Status(str, Enum):
    OK = "ok"
    OVERDUE = "overdue"
    DUE_SOON = "due_soon"
    EXPIRED = "expired"
    MISSING = "missing"
    NEEDS_DETAILS = "needs_details"
    FAILS_STANDARD = "fails_standard"


@dataclass(frozen=True)
class CheckResult:
    cert_type: CertType
    status: Status
    expiry: date | None
    message: str


def add_years(d: date, years: int) -> date:
    """Add whole years, moving 29 February to 28 February when needed."""
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


def expiry_for(cert_type: CertType, issue_date: date | None, stated_expiry: date | None) -> date | None:
    """Return the expiry date: the stated one if present, else issue + default validity."""
    if stated_expiry:
        return stated_expiry
    if issue_date:
        return add_years(issue_date, VALIDITY_YEARS[cert_type])
    return None


def check_certificate(
    cert_type: CertType,
    issue_date: date | None,
    stated_expiry: date | None,
    epc_rating: str | None = None,
    today: date | None = None,
    outcome: str | None = None,
) -> CheckResult:
    """Decide whether one certificate keeps the property compliant.

    Order matters: missing, then expired, then a failed standard, then details we still need.
    A certificate only counts as valid when it shows it passed (EICR result, real EPC rating).
    """
    today = today or date.today()
    label = CERT_LABELS[cert_type]
    expiry = expiry_for(cert_type, issue_date, stated_expiry)

    if expiry is None:
        return CheckResult(cert_type, Status.MISSING, None, f"{label}: not uploaded yet.")

    if expiry < today:
        return CheckResult(cert_type, Status.EXPIRED, expiry, f"{label}: expired on {expiry:%d %b %Y}.")

    if cert_type is CertType.EPC:
        rating = (epc_rating or "").strip().upper()
        if rating not in EPC_RATINGS:
            return CheckResult(cert_type, Status.NEEDS_DETAILS, expiry, f"{label}: add the energy rating (A to G).")
        if rating not in LETTABLE_EPC_RATINGS:
            return CheckResult(cert_type, Status.FAILS_STANDARD, expiry,
                               f"{label}: rating {rating} is below E, so the property cannot normally be let.")

    if cert_type is CertType.EICR:
        if outcome == "unsatisfactory":
            return CheckResult(cert_type, Status.FAILS_STANDARD, expiry,
                               f"{label}: unsatisfactory. Get the remedial work done within 28 days.")
        if outcome not in PASSING_EICR_OUTCOMES:
            return CheckResult(cert_type, Status.NEEDS_DETAILS, expiry,
                               f"{label}: add the overall result (satisfactory or unsatisfactory).")

    if expiry <= today + timedelta(days=DUE_SOON_DAYS):
        days = (expiry - today).days
        return CheckResult(cert_type, Status.DUE_SOON, expiry, f"{label}: expires in {days} days ({expiry:%d %b %Y}).")

    return CheckResult(cert_type, Status.OK, expiry, f"{label}: valid until {expiry:%d %b %Y}.")


def required_certs(has_gas: bool) -> list[CertType]:
    certs = [CertType.EICR, CertType.EPC]
    if has_gas:
        certs.insert(0, CertType.GAS_SAFETY)
    return certs
