"""Turn a property's approved certificates into compliance checks."""

from __future__ import annotations

from datetime import date

from app.models import Certificate, Property
from app.rules import VALIDITY_YEARS, CertType, CheckResult, Status, add_years, check_certificate, required_certs

STATUS_ORDER = [Status.OVERDUE, Status.EXPIRED, Status.FAILS_STANDARD, Status.MISSING, Status.NEEDS_DETAILS, Status.DUE_SOON, Status.OK]


def _inspected_on(cert: Certificate, cert_type: CertType) -> date:
    """When the inspection happened, worked back from the expiry date if only that is known."""
    if cert.issue_date:
        return cert.issue_date
    if cert.expiry_date:
        return add_years(cert.expiry_date, -VALIDITY_YEARS[cert_type])
    return date.min


def latest_certificate(prop: Property, cert_type: CertType) -> Certificate | None:
    """The approved certificate from the most recent inspection.

    The newest inspection wins even if an older certificate expires later, so a failed
    report is never hidden behind an earlier pass.
    """
    matches = [c for c in prop.certificates if c.approved and c.cert_type == cert_type.value]
    return max(matches, default=None,
               key=lambda c: (_inspected_on(c, cert_type), c.expiry_date or date.min, c.id or 0))


def property_checks(prop: Property, today: date | None = None) -> list[CheckResult]:
    """One check per required certificate, using the latest approved certificate of each type."""
    results = []
    for cert_type in required_certs(prop.has_gas):
        latest = latest_certificate(prop, cert_type)
        if latest is None:
            results.append(check_certificate(cert_type, None, None, today=today))
        else:
            results.append(check_certificate(cert_type, latest.issue_date, latest.expiry_date, latest.epc_rating,
                                             today=today, outcome=latest.outcome))
    return results


def overall_status(checks: list[CheckResult]) -> Status:
    for status in STATUS_ORDER:
        if any(c.status is status for c in checks):
            return status
    return Status.OK
