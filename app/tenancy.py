"""Tenancy checks for landlords in England: deposit, written terms, HMO licence and Right to Rent.

Record-keeping aids based on GOV.UK guidance (November 2026), not legal advice.
A property without a tenancy start date is treated as not let, so only the HMO check applies.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from app.models import Property, RightToRentCheck
from app.register import REGIONS, SERVICE_OPENS, in_england, region_from_postcode
from app.rules import Status, add_years

DEPOSIT_DAYS = 30            # protect the deposit and give the prescribed information within 30 days
DEPOSIT_CAP_WEEKS = 5        # Tenant Fees Act 2019: 5 weeks' rent (6 if annual rent is £50,000 or more)
DEPOSIT_CAP_WEEKS_HIGH = 6
HIGH_RENT_GBP = 50_000
HMO_RENEW_DAYS = 60          # councils ask for renewals at least 2 months before the licence ends
RTR_DUE_SOON_DAYS = 30

DEPOSIT_SCHEMES = {
    "dps": "Deposit Protection Service (DPS)",
    "mydeposits": "mydeposits",
    "tds": "Tenancy Deposit Scheme (TDS)",
}

# Reminder milestones (days before the date) for each kind of check.
REMINDER_DAYS = {
    "deposit_protection": (7, 0),
    "prescribed_info": (7, 0),
    "hmo_licence": (60, 30, 7, 0),
    "right_to_rent": (30, 7, 0),
    "landlord_register": (60, 30, 7, 0),
    "repair": (1, 0),
}


@dataclass(frozen=True)
class LegalCheck:
    key: str
    label: str
    status: Status
    message: str
    due: date | None = None      # set only while something still needs doing by that date
    deadline_word: str = "is due"  # "expires" for licences
    ok_label: str = "Done"  # badge text when the status is OK
    link: str | None = None  # where to fix it, if not the tenancy page


def _d(day: date) -> str:
    return f"{day.day} {day:%b %Y}"


def _countdown(label: str, key: str, due: date, today: date, action: str) -> LegalCheck:
    days = (due - today).days
    if days < 0:
        return LegalCheck(key, label, Status.OVERDUE, f"{action}: was due by {_d(due)}.", due)
    when = "today" if days == 0 else f"in {days} day{'' if days == 1 else 's'}"
    return LegalCheck(key, label, Status.DUE_SOON, f"{action} by {_d(due)} ({when}).", due)


def annual_rent(prop: Property) -> float:
    per_year = {"monthly": 12, "weekly": 52, "four_weekly": 13}.get(prop.rent_frequency, 12)
    return (prop.rent_amount_gbp or 0) * per_year


def deposit_cap(prop: Property) -> float:
    rent = annual_rent(prop)
    weeks = DEPOSIT_CAP_WEEKS_HIGH if rent >= HIGH_RENT_GBP else DEPOSIT_CAP_WEEKS
    return round(rent / 52 * weeks, 2)


def deposit_checks(prop: Property, today: date) -> list[LegalCheck]:
    amount = prop.deposit_amount_gbp or 0
    if amount <= 0:
        return []
    if not prop.deposit_received_on:
        return [LegalCheck("deposit_protection", "Deposit protection", Status.NEEDS_DETAILS,
                           "Add the date you received the deposit, so we can track the 30-day deadline.")]
    deadline = prop.deposit_received_on + timedelta(days=DEPOSIT_DAYS)
    checks = []

    cap = deposit_cap(prop)
    if cap and amount > cap + 0.01:
        checks.append(LegalCheck("deposit_cap", "Deposit amount", Status.FAILS_STANDARD,
                                 f"£{amount:,.2f} is more than the legal cap of £{cap:,.2f}. Refund the difference."))

    label = "Deposit protection"
    if prop.deposit_protected_on:
        scheme = DEPOSIT_SCHEMES.get(prop.deposit_scheme or "", "a scheme")
        if prop.deposit_protected_on <= deadline:
            checks.append(LegalCheck("deposit_protection", label, Status.OK,
                                     f"Protected with {scheme} on {_d(prop.deposit_protected_on)}."))
        else:
            checks.append(LegalCheck("deposit_protection", label, Status.FAILS_STANDARD,
                                     f"Protected after the 30-day limit ({_d(deadline)}). "
                                     "Get advice before serving any notice."))
    else:
        checks.append(_countdown(label, "deposit_protection", deadline, today, "Protect the deposit"))

    label = "Deposit prescribed information"
    if prop.prescribed_info_on:
        if prop.prescribed_info_on <= deadline:
            checks.append(LegalCheck("prescribed_info", label, Status.OK,
                                     f"Given to the tenants on {_d(prop.prescribed_info_on)}."))
        else:
            checks.append(LegalCheck("prescribed_info", label, Status.FAILS_STANDARD,
                                     f"Given after the 30-day limit ({_d(deadline)}). "
                                     "Get advice before serving any notice."))
    else:
        checks.append(_countdown(label, "prescribed_info", deadline, today, "Give the tenants the prescribed information"))
    return checks


def terms_check(prop: Property) -> LegalCheck:
    label = "Written terms for tenants"
    if prop.written_terms_on:
        return LegalCheck("written_terms", label, Status.OK, f"Given on {_d(prop.written_terms_on)}.")
    return LegalCheck("written_terms", label, Status.MISSING,
                      "Record when you gave the written statement of terms "
                      "(or the government Information Sheet, for tenancies that began before 1 May 2026).")


def hmo_check(prop: Property, today: date) -> LegalCheck | None:
    if not prop.hmo_licence_required:
        return None
    label = "HMO licence"
    expiry = prop.hmo_licence_expiry
    if not expiry:
        return LegalCheck("hmo_licence", label, Status.MISSING, "Add the licence number and expiry date.")
    if expiry < today:
        return LegalCheck("hmo_licence", label, Status.EXPIRED, f"Expired on {_d(expiry)}.", expiry, "expires")
    if expiry <= today + timedelta(days=HMO_RENEW_DAYS):
        days = (expiry - today).days
        return LegalCheck("hmo_licence", label, Status.DUE_SOON,
                          f"Expires in {days} days ({_d(expiry)}). Apply to your council to renew now.",
                          expiry, "expires")
    return LegalCheck("hmo_licence", label, Status.OK, f"Valid until {_d(expiry)}.", expiry, "expires", "Valid")


def follow_up_date(check: RightToRentCheck) -> date | None:
    """GOV.UK: do the follow-up just before the later of the permission end date or 12 months after the check."""
    if not check.time_limited:
        return None
    if not check.permission_ends:
        return None
    return max(check.permission_ends, add_years(check.checked_on, 1))


def latest_rtr_checks(prop: Property) -> list[RightToRentCheck]:
    """The most recent check for each tenant; a new check replaces the earlier one."""
    latest: dict[str, RightToRentCheck] = {}
    for c in sorted(prop.right_to_rent, key=lambda c: (c.checked_on, c.id or 0)):
        latest[c.tenant_name.strip().lower()] = c
    return sorted(latest.values(), key=lambda c: c.tenant_name.lower())


def right_to_rent_checks(prop: Property, today: date) -> list[LegalCheck]:
    checks = latest_rtr_checks(prop)
    if not checks:
        return [LegalCheck("right_to_rent", "Right to Rent", Status.MISSING,
                           "Record the Right to Rent check for each adult tenant.")]
    results = []
    for c in checks:
        label = f"Right to Rent ({c.tenant_name})"
        if not c.time_limited:
            results.append(LegalCheck("right_to_rent", label, Status.OK,
                                      f"Checked on {_d(c.checked_on)}. No follow-up needed."))
            continue
        due = follow_up_date(c)
        if due is None:
            results.append(LegalCheck("right_to_rent", label, Status.NEEDS_DETAILS,
                                      "Add the date their permission to stay ends, so we can time the follow-up."))
        elif due < today:
            results.append(LegalCheck("right_to_rent", label, Status.OVERDUE,
                                      f"Follow-up check was due by {_d(due)}.", due))
        elif due <= today + timedelta(days=RTR_DUE_SOON_DAYS):
            results.append(LegalCheck("right_to_rent", label, Status.DUE_SOON,
                                      f"Do the follow-up check just before {_d(due)}.", due))
        else:
            results.append(LegalCheck("right_to_rent", label, Status.OK,
                                      f"Checked on {_d(c.checked_on)}. Follow-up due {_d(due)}.", due,
                                      ok_label="On track"))
    return results


def register_info(prop: Property) -> dict | None:
    """The property's region and registration window, or None outside England."""
    if not in_england(prop.postcode):
        return None
    guessed, check = region_from_postcode(prop.postcode)
    key = prop.register_region if prop.register_region in REGIONS else guessed
    if key is None:
        return {"key": None, "name": None, "opens": None, "deadline": None, "guessed": True, "check": True}
    name, opens, deadline = REGIONS[key]
    chosen = prop.register_region in REGIONS
    return {"key": key, "name": name, "opens": opens, "deadline": deadline,
            "guessed": not chosen, "check": check and not chosen}


def register_check(prop: Property, today: date) -> LegalCheck | None:
    info = register_info(prop)
    if info is None:
        return None
    label = "Landlord register"
    if prop.registered_on:
        number = f" (property registration number {prop.registration_number})" if prop.registration_number else ""
        return LegalCheck("landlord_register", label, Status.OK, f"Registered on {_d(prop.registered_on)}{number}.")
    if info["deadline"] is None:
        return LegalCheck("landlord_register", label, Status.NEEDS_DETAILS,
                          "Choose the property's region so we can show your registration deadline.")
    deadline = info["deadline"]
    days = (deadline - today).days
    if days < 0:
        return LegalCheck("landlord_register", label, Status.OVERDUE,
                          f"Should have been registered by {_d(deadline)} ({info['name']}).", deadline)
    if days <= 60:
        return LegalCheck("landlord_register", label, Status.DUE_SOON,
                          f"Register by {_d(deadline)} ({info['name']}), {days} day{'' if days == 1 else 's'} left.",
                          deadline)
    opens = max(SERVICE_OPENS, today)
    start = "now" if today >= SERVICE_OPENS else f"from {_d(opens)}"
    return LegalCheck("landlord_register", label, Status.OK,
                      f"Register by {_d(deadline)} ({info['name']}). You can register {start}.", deadline,
                      ok_label="Not due yet")


def copies_check(prop: Property, today: date) -> LegalCheck | None:
    """Gas and EICR copies must reach existing tenants within 28 days of the check; all three before move-in."""
    from app.compliance import latest_certificate
    from app.rules import CertType, required_certs

    labels = {CertType.GAS_SAFETY: "gas safety record", CertType.EICR: "electrical report", CertType.EPC: "EPC"}
    missing, late = [], []
    for cert_type in required_certs(prop.has_gas):
        cert = latest_certificate(prop, cert_type)
        if cert is None:
            continue  # the missing certificate is flagged elsewhere
        if not cert.given_to_tenants_on:
            missing.append(labels[cert_type])
        elif (cert_type is not CertType.EPC and cert.issue_date and prop.tenancy_start
              and prop.tenancy_start <= cert.issue_date
              and cert.given_to_tenants_on > cert.issue_date + timedelta(days=28)):
            late.append(labels[cert_type])
    label = "Copies given to tenants"
    if missing:
        return LegalCheck("certificate_copies", label, Status.NEEDS_DETAILS,
                          f"Record when you gave tenants a copy of the {', '.join(missing)}. "
                          "Gas and electrical copies are due within 28 days of the check.")
    if late:
        return LegalCheck("certificate_copies", label, Status.FAILS_STANDARD,
                          f"The {', '.join(late)} reached tenants more than 28 days after the check.")
    if any(latest_certificate(prop, t) for t in required_certs(prop.has_gas)):
        return LegalCheck("certificate_copies", label, Status.OK, "Tenants have a copy of each certificate.")
    return None


def is_let(prop: Property) -> bool:
    return prop.tenancy_start is not None


def legal_checks(prop: Property, today: date | None = None) -> list[LegalCheck]:
    today = today or date.today()
    checks: list[LegalCheck] = []
    if is_let(prop):
        checks += deposit_checks(prop, today)
        checks.append(terms_check(prop))
        copies = copies_check(prop, today)
        if copies:
            checks.append(copies)
        checks += right_to_rent_checks(prop, today)
        register = register_check(prop, today)
        if register:
            checks.insert(0, register)
    hmo = hmo_check(prop, today)
    if hmo:
        checks.append(hmo)
    from app.rent import rent_check
    from app.repairs import repair_checks
    rent = rent_check(prop, today)
    if rent:
        checks.append(rent)
    checks += repair_checks(prop, today)
    return checks
