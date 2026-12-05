"""'Try the demo': a sample landlord account with realistic records, deleted after a day."""

from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session, select

from app.accounts import erase_user
from app.auth import hash_password
from app.models import Certificate, EvidenceEntry, Property, RentPayment, RightToRentCheck, User
from app.rent import due_dates

DEMO_HOURS = 24


def create_demo_user(session: Session, today: date | None = None) -> User:
    today = today or date.today()
    days = lambda n: today + timedelta(days=n)  # noqa: E731
    user = User(email=f"demo-{secrets.token_hex(6)}@demo.invalid", name="Sam (demo)",
                password_hash=hash_password(secrets.token_urlsafe(24)), is_demo=True,
                reminders_enabled=False, digest_enabled=False)
    session.add(user)
    session.flush()

    elm = Property(user_id=user.id, address="14 Elm Road, London", postcode="NW4 3AB", bedrooms=2, occupants=2,
                   rent_amount_gbp=1650, has_gas=True, tenancy_start=days(-300), deposit_amount_gbp=1900,
                   deposit_received_on=days(-302), deposit_protected_on=days(-295), deposit_scheme="dps",
                   prescribed_info_on=days(-295), written_terms_on=days(-305))
    brent = Property(user_id=user.id, address="Flat 2, 9 Broad Street, Birmingham", postcode="B1 2HF", bedrooms=1,
                     occupants=1, rent_amount_gbp=950, has_gas=False, tenancy_start=days(-22),
                     deposit_amount_gbp=1090, deposit_received_on=days(-24), written_terms_on=days(-23))
    mill = Property(user_id=user.id, address="7 Mill Lane, Bristol", postcode="BS3 4AB", bedrooms=5, occupants=5,
                    rent_amount_gbp=3400, has_gas=True, tenancy_start=days(-400), deposit_amount_gbp=3900,
                    deposit_received_on=days(-401), deposit_protected_on=days(-390), deposit_scheme="mydeposits",
                    prescribed_info_on=days(-390), hmo_licence_required=True, hmo_licence_number="HMO/2022/0417",
                    hmo_licence_expiry=days(45))
    session.add_all([elm, brent, mill])
    session.flush()

    # Rent: two tenants always pay on time; Broad Street's latest payment hasn't arrived yet.
    for prop, skip_last in ((elm, False), (mill, False), (brent, True)):
        dues = due_dates(prop, today)
        for due in dues[:-1] if skip_last else dues:
            session.add(RentPayment(property_id=prop.id, paid_on=due, amount_gbp=prop.rent_amount_gbp,
                                    method="standing_order"))

    cert = lambda prop, kind, issued, **kw: Certificate(  # noqa: E731
        property_id=prop.id, cert_type=kind, issue_date=issued, approved=True, extracted_by="manual", **kw)
    session.add_all([
        cert(elm, "gas_safety", days(-325), reference="GSR-48211", given_to_tenants_on=days(-320)),
        cert(elm, "eicr", days(-700), outcome="satisfactory", reference="EICR-2025-1180", given_to_tenants_on=days(-305)),
        cert(elm, "epc", date(2021, 4, 2), epc_rating="C", given_to_tenants_on=days(-305)),
        cert(brent, "eicr", days(-1840), outcome="satisfactory", reference="EICR-2021-0932"),
        cert(brent, "epc", date(2019, 8, 14), epc_rating="D"),
        cert(mill, "gas_safety", days(-200), reference="GSR-77310"),
        cert(mill, "eicr", days(-400), outcome="satisfactory"),
        cert(mill, "epc", date(2018, 1, 9), epc_rating="F"),
    ])
    session.add_all([
        RightToRentCheck(property_id=elm.id, tenant_name="Ada Obi", checked_on=days(-310), time_limited=True,
                         permission_ends=days(20)),
        RightToRentCheck(property_id=elm.id, tenant_name="Tom Reyes", checked_on=days(-310)),
        RightToRentCheck(property_id=brent.id, tenant_name="Priya Shah", checked_on=days(-25)),
        EvidenceEntry(property_id=elm.id, occurred_on=days(-40), category="repair",
                      title="Boiler pressure dropping", notes="Engineer booked and fixed the valve the same week."),
    ])
    session.commit()
    session.refresh(user)
    return user


def cleanup_demos(session: Session, upload_dir: Path, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=DEMO_HOURS)
    removed = 0
    for user in session.exec(select(User).where(User.is_demo == True)).all():  # noqa: E712
        created = user.created_at if user.created_at.tzinfo else user.created_at.replace(tzinfo=timezone.utc)
        if created < cutoff:
            erase_user(session, user, upload_dir)
            removed += 1
    return removed
