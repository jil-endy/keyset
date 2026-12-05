"""The action plan: everything that needs doing across a landlord's properties, most urgent first."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from app.compliance import STATUS_ORDER, property_checks
from app.models import Property
from app.rules import CERT_LABELS, CertType, Status
from app.tenancy import legal_checks

HORIZON_DAYS = 30
NEEDS_ACTION = {Status.OVERDUE, Status.EXPIRED, Status.FAILS_STANDARD, Status.MISSING, Status.NEEDS_DETAILS,
                Status.DUE_SOON}


@dataclass(frozen=True)
class ActionItem:
    property_id: int
    address: str
    label: str
    detail: str
    status: Status
    due: date | None
    link: str

    @property
    def group(self) -> str:
        if self.status in (Status.OVERDUE, Status.EXPIRED, Status.FAILS_STANDARD):
            return "now"
        if self.status in (Status.MISSING, Status.NEEDS_DETAILS):
            return "details"
        return "soon"


def _detail(message: str, label: str) -> str:
    """Certificate messages start with their label ("Gas safety record (CP12): expires…"); drop it."""
    prefix = f"{label}: "
    text = message[len(prefix):] if message.startswith(prefix) else message
    return text[:1].upper() + text[1:]


def property_actions(prop: Property, today: date, horizon: int = HORIZON_DAYS) -> list[ActionItem]:
    items = []
    soon = today + timedelta(days=horizon)
    for cert in prop.certificates:
        if not cert.approved:
            label = CERT_LABELS.get(CertType(cert.cert_type), "Certificate") if cert.cert_type in {c.value for c in CertType} \
                else "Certificate"
            items.append(ActionItem(prop.id, prop.address, label, "Uploaded but not approved yet. Check the details.",
                                    Status.NEEDS_DETAILS, None, f"/certificates/{cert.id}/review"))
    for check in property_checks(prop, today=today):
        label = CERT_LABELS[check.cert_type]
        if check.status in NEEDS_ACTION or (check.expiry and check.expiry <= soon):
            items.append(ActionItem(prop.id, prop.address, label, _detail(check.message, label), check.status,
                                    check.expiry, f"/properties/{prop.id}#upload"))
    for check in legal_checks(prop, today=today):
        if check.status in NEEDS_ACTION or (check.due and check.due <= soon):
            items.append(ActionItem(prop.id, prop.address, check.label, check.message, check.status, check.due,
                                    check.link or f"/properties/{prop.id}/tenancy"))
    return items


def action_plan(props: list[Property], today: date | None = None, horizon: int = HORIZON_DAYS) -> list[ActionItem]:
    today = today or date.today()
    items = [item for p in props for item in property_actions(p, today, horizon)]
    return sorted(items, key=lambda i: (STATUS_ORDER.index(i.status) if i.status in STATUS_ORDER else 99,
                                        i.due or date.max, i.address))
