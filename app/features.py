"""Pages for rent, repairs, inventories, sending certificates, certificate-first setup and billing.
Registered on the app at the end of app.main."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlmodel import Session, select

from app import billing
from app.alerts import alert_owner
from app import main as core
from app.auth import current_user
from app.db import get_session
from app.extract import extract, split_address
from app.files import detect_file
from app.inventory import CONDITIONS, KINDS, PHOTO_TYPES, ROOM_SUGGESTIONS, compare, latest_check_in, rooms
from app.mailer import attach, new_message, send
from app.models import (
    Certificate,
    EvidenceEntry,
    Inventory,
    InventoryItem,
    Property,
    RentPayment,
    RepairRequest,
    SubscriptionEvent,
    User,
)
from app.ratelimit import LoginLimiter
from app.rent import PAYMENT_METHODS, PERIOD_WORDS, position
from app.repairs import CATEGORIES, missed_steps, next_step, repair_status
from app.rules import CERT_LABELS, CertType

router = APIRouter()
send_limiter = LoginLimiter(max_failures=20, window=3600)  # certificate emails to tenants, per landlord per hour
EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
MAX_AMOUNT = 1_000_000


def _page(request: Request, name: str, context: dict, status_code: int = 200):
    return core.templates.TemplateResponse(request, name, context, status_code=status_code)


def _amount(text: str, label: str, allow_zero: bool = False) -> float:
    try:
        value = float((text or "").replace("£", "").replace(",", "").strip())
    except ValueError:
        raise ValueError(f"Enter {label} as an amount in pounds, like 950.") from None
    if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero) or value > MAX_AMOUNT:
        raise ValueError(f"Enter {label} as an amount between £0.01 and £1,000,000.")
    return round(value, 2)


def _past_date(text: str, label: str, required: bool = True) -> date | None:
    today = date.today()
    value = core._optional_date(text, label, today)
    if value is None and required:
        raise ValueError(f"Enter {label}.")
    if value and value > today:
        raise ValueError(f"{label[:1].upper()}{label[1:]} can't be in the future.")
    return value


def _owned(session: Session, model, obj_id: int, user: User, what: str):
    obj = session.get(model, obj_id)
    if obj is None:
        raise HTTPException(404, f"{what} not found")
    core.get_property(session, obj.property_id, user)  # 404 unless it belongs to this landlord
    return obj


def _store_upload(data: bytes, extension: str, prefix: str) -> tuple[str, str]:
    name = f"{prefix}-{uuid.uuid4().hex}{extension}"
    (core.UPLOAD_DIR / name).write_bytes(data)
    return name, hashlib.sha256(data).hexdigest()


def _read_upload(file: UploadFile, allowed: set[str]) -> tuple[bytes, str, str]:
    data = file.file.read(core.MAX_UPLOAD_BYTES + 1)
    if len(data) > core.MAX_UPLOAD_BYTES:
        raise ValueError("The file is larger than 10 MB.")
    detected = detect_file(data)
    if detected is None or detected[0] not in allowed:
        raise ValueError("Upload a photo (JPG, PNG or WEBP)." if "application/pdf" not in allowed
                         else "Upload a PDF, JPG, PNG or WEBP file.")
    return data, detected[0], detected[1]


# ---------- rent ----------

def _rent_page(request, user, prop, error="", status_code=200):
    pos = position(prop)
    return _page(request, "rent.html", {
        "user": user, "prop": prop, "pos": pos, "error": error, "methods": PAYMENT_METHODS,
        "period": PERIOD_WORDS.get(prop.rent_frequency, "month"), "today": date.today().isoformat(),
        "ledger": list(reversed(pos.ledger))[:60],
    }, status_code)


@router.get("/properties/{property_id}/rent", response_class=HTMLResponse)
def rent_page(property_id: int, request: Request, user: User = Depends(current_user),
              session: Session = Depends(get_session)):
    return _rent_page(request, user, core.get_property(session, property_id, user))


@router.post("/properties/{property_id}/rent/settings", response_class=HTMLResponse)
def rent_settings(property_id: int, request: Request, rent_tracking_from: str = Form(""),
                  user: User = Depends(current_user),
                  session: Session = Depends(get_session)):
    prop = core.get_property(session, property_id, user)
    try:
        start = core._optional_date(rent_tracking_from, "the first rent due date", date.today())
    except ValueError as exc:
        return _rent_page(request, user, prop, error=str(exc), status_code=400)
    prop.rent_tracking_from = start
    session.add(prop)
    session.commit()
    core.flash(request, "Rent settings saved.")
    return RedirectResponse(f"/properties/{prop.id}/rent", status_code=303)


@router.post("/properties/{property_id}/rent/payments", response_class=HTMLResponse)
def add_rent_payment(property_id: int, request: Request, paid_on: str = Form(""), amount_gbp: str = Form(""),
                     method: str = Form("bank_transfer"), note: str = Form(""), user: User = Depends(current_user),
                     session: Session = Depends(get_session)):
    prop = core.get_property(session, property_id, user)
    try:
        when = _past_date(paid_on, "the date it was paid")
        amount = _amount(amount_gbp, "the amount paid")
    except ValueError as exc:
        return _rent_page(request, user, prop, error=str(exc), status_code=400)
    payment = RentPayment(property_id=prop.id, paid_on=when, amount_gbp=amount,
                          method=method if method in PAYMENT_METHODS else "other", note=note.strip()[:300])
    session.add(payment)
    session.commit()
    core.flash(request, f"Payment of £{amount:,.2f} recorded.")
    return RedirectResponse(f"/properties/{prop.id}/rent", status_code=303)


@router.post("/rent-payments/{payment_id}/delete")
def delete_rent_payment(payment_id: int, request: Request, user: User = Depends(current_user),
                        session: Session = Depends(get_session)):
    payment = _owned(session, RentPayment, payment_id, user, "Payment")
    session.delete(payment)
    session.commit()
    core.flash(request, "Payment removed.")
    return RedirectResponse(f"/properties/{payment.property_id}/rent", status_code=303)


@router.get("/properties/{property_id}/rent.csv")
def rent_csv(property_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
    prop = core.get_property(session, property_id, user)
    rows = [["Date", "Item", "Charge (GBP)", "Paid (GBP)", "Balance (GBP)", "Method", "Note"]]
    for line in position(prop).ledger:
        p = line["payment"]
        rows.append([line["date"].isoformat(), line["label"],
                     f"{line['charge']:.2f}" if line["charge"] is not None else "",
                     f"{line['paid']:.2f}" if line["paid"] is not None else "", f"{line['balance']:.2f}",
                     PAYMENT_METHODS.get(p.method, p.method) if p else "", p.note if p else ""])
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return Response(buf.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="rent-statement-{prop.postcode.replace(" ", "")}.csv"',
        "Cache-Control": "private, no-store"})


# ---------- repairs ----------

def _repairs_page(request, user, prop, error="", status_code=200):
    today = date.today()
    repairs = sorted(prop.repairs, key=lambda r: (r.completed_on is not None, r.reported_on), reverse=False)
    rows = [{"r": r, "step": next_step(r), "status": repair_status(r, today), "late": missed_steps(r)}
            for r in repairs]
    return _page(request, "repairs.html", {"user": user, "prop": prop, "rows": rows, "categories": CATEGORIES,
                                           "error": error, "today": today.isoformat()}, status_code)


@router.get("/properties/{property_id}/repairs", response_class=HTMLResponse)
def repairs_page(property_id: int, request: Request, user: User = Depends(current_user),
                 session: Session = Depends(get_session)):
    return _repairs_page(request, user, core.get_property(session, property_id, user))


@router.post("/properties/{property_id}/repairs", response_class=HTMLResponse)
def add_repair(property_id: int, request: Request, reported_on: str = Form(""), category: str = Form("routine"),
               title: str = Form(""), details: str = Form(""), user: User = Depends(current_user),
               session: Session = Depends(get_session)):
    prop = core.get_property(session, property_id, user)
    try:
        when = _past_date(reported_on, "the date it was reported")
        if category not in CATEGORIES:
            raise ValueError("Choose how urgent the repair is.")
        if not title.strip():
            raise ValueError("Describe the repair in a few words.")
    except ValueError as exc:
        return _repairs_page(request, user, prop, error=str(exc), status_code=400)
    repair = RepairRequest(property_id=prop.id, reported_on=when, category=category, title=title.strip()[:200],
                           details=details.strip()[:3000])
    session.add(repair)
    # Each report also goes in the evidence log, which can't be edited later.
    session.add(EvidenceEntry(property_id=prop.id, occurred_on=when, category="repair",
                              title=f"Repair reported: {repair.title}",
                              notes=f"{CATEGORIES[category]['label']}. {repair.details}".strip()))
    session.commit()
    step = next_step(repair)
    due = f" {step[0]} by {step[1].day} {step[1]:%b %Y}." if step else ""
    core.flash(request, f"Repair logged.{due}")
    return RedirectResponse(f"/properties/{prop.id}/repairs", status_code=303)


REPAIR_STEPS = {
    "investigated_on": "Investigated",
    "summary_sent_on": "Written summary sent to the tenant",
    "made_safe_on": "Made safe",
    "completed_on": "Repair finished",
}


@router.post("/repairs/{repair_id}/step", response_class=HTMLResponse)
def repair_step(repair_id: int, request: Request, step: str = Form(...), on: str = Form(""),
                user: User = Depends(current_user), session: Session = Depends(get_session)):
    repair = _owned(session, RepairRequest, repair_id, user, "Repair")
    prop = core.get_property(session, repair.property_id, user)
    try:
        if step not in REPAIR_STEPS:
            raise ValueError("Choose a step.")
        when = _past_date(on, "the date")
        if when < repair.reported_on:
            raise ValueError("That date is before the repair was reported.")
        if getattr(repair, step):
            raise ValueError("That step is already recorded. Steps can't be changed once saved.")
    except ValueError as exc:
        return _repairs_page(request, user, prop, error=str(exc), status_code=400)
    setattr(repair, step, when)
    session.add(repair)
    session.add(EvidenceEntry(property_id=prop.id, occurred_on=when, category="repair",
                              title=f"{REPAIR_STEPS[step]}: {repair.title}"))
    session.commit()
    core.flash(request, f"{REPAIR_STEPS[step]} on {when.day} {when:%b %Y}.")
    return RedirectResponse(f"/properties/{prop.id}/repairs", status_code=303)


# ---------- inventories ----------

def _inventories(session: Session, prop: Property) -> list[Inventory]:
    return list(session.exec(select(Inventory).where(Inventory.property_id == prop.id)
                             .order_by(Inventory.conducted_on.desc(), Inventory.id.desc())).all())


@router.get("/properties/{property_id}/inventories", response_class=HTMLResponse)
def inventories_page(property_id: int, request: Request, user: User = Depends(current_user),
                     session: Session = Depends(get_session)):
    prop = core.get_property(session, property_id, user)
    return _page(request, "inventories.html", {"user": user, "prop": prop, "inventories": _inventories(session, prop),
                                               "kinds": KINDS, "today": date.today().isoformat(), "error": ""})


@router.post("/properties/{property_id}/inventories", response_class=HTMLResponse)
def create_inventory(property_id: int, request: Request, kind: str = Form("check_in"), conducted_on: str = Form(""),
                     tenant_names: str = Form(""), notes: str = Form(""), copy_from_check_in: bool = Form(False),
                     user: User = Depends(current_user), session: Session = Depends(get_session)):
    prop = core.get_property(session, property_id, user)
    try:
        if kind not in KINDS:
            raise ValueError("Choose check-in or check-out.")
        when = _past_date(conducted_on, "the inventory date")
    except ValueError as exc:
        return _page(request, "inventories.html", {"user": user, "prop": prop, "inventories": _inventories(session, prop),
                                                   "kinds": KINDS, "today": date.today().isoformat(),
                                                   "error": str(exc)}, 400)
    inv = Inventory(property_id=prop.id, kind=kind, conducted_on=when, tenant_names=tenant_names.strip()[:300],
                    notes=notes.strip()[:3000])
    session.add(inv)
    session.commit()
    session.refresh(inv)
    if kind == "check_out" and copy_from_check_in:
        source = latest_check_in(_inventories(session, prop), before=when)
        if source:  # same rooms and items, ready to re-grade; photos are taken fresh
            for item in sorted(source.items, key=lambda i: i.id or 0):
                session.add(InventoryItem(inventory_id=inv.id, room=item.room, item=item.item,
                                          condition=item.condition, notes=""))
            session.commit()
    return RedirectResponse(f"/inventories/{inv.id}", status_code=303)


def _inventory(session: Session, inv_id: int, user: User) -> tuple[Inventory, Property]:
    inv = _owned(session, Inventory, inv_id, user, "Inventory")
    return inv, core.get_property(session, inv.property_id, user)


def _inventory_page(request, user, session, inv, prop, error="", status_code=200):
    check_in = latest_check_in(_inventories(session, prop), before=inv.conducted_on) if inv.kind == "check_out" else None
    return _page(request, "inventory.html", {
        "user": user, "prop": prop, "inv": inv, "rooms": rooms(inv), "conditions": CONDITIONS, "kinds": KINDS,
        "suggestions": ROOM_SUGGESTIONS, "error": error, "check_in": check_in,
        "changes": compare(check_in, inv) if check_in else [],
    }, status_code)


@router.get("/inventories/{inv_id}", response_class=HTMLResponse)
def inventory_page(inv_id: int, request: Request, user: User = Depends(current_user),
                   session: Session = Depends(get_session)):
    inv, prop = _inventory(session, inv_id, user)
    return _inventory_page(request, user, session, inv, prop)


@router.post("/inventories/{inv_id}/items", response_class=HTMLResponse)
def add_inventory_item(inv_id: int, request: Request, room: str = Form(""), item: str = Form(""),
                       condition: str = Form("good"), notes: str = Form(""), photo: UploadFile | None = File(None),
                       user: User = Depends(current_user), session: Session = Depends(get_session)):
    inv, prop = _inventory(session, inv_id, user)
    try:
        if inv.locked_at:
            raise ValueError("This inventory is signed off, so it can't be changed.")
        if not room.strip() or not item.strip():
            raise ValueError("Enter the room and the item.")
        if condition not in CONDITIONS:
            raise ValueError("Choose a condition.")
        stored = None
        if photo is not None and photo.filename:
            data, _media, extension = _read_upload(photo, PHOTO_TYPES)
            stored = _store_upload(data, extension, "inventory")
    except ValueError as exc:
        return _inventory_page(request, user, session, inv, prop, error=str(exc), status_code=400)
    session.add(InventoryItem(inventory_id=inv.id, room=" ".join(room.split())[:80], item=" ".join(item.split())[:120],
                              condition=condition, notes=notes.strip()[:1000],
                              photo_file=stored[0] if stored else None, photo_sha256=stored[1] if stored else None))
    session.commit()
    return RedirectResponse(f"/inventories/{inv.id}#add", status_code=303)


@router.post("/inventory-items/{item_id}/update", response_class=HTMLResponse)
def update_inventory_item(item_id: int, request: Request, condition: str = Form(...), notes: str = Form(""),
                          photo: UploadFile | None = File(None), user: User = Depends(current_user),
                          session: Session = Depends(get_session)):
    item = session.get(InventoryItem, item_id)
    if item is None:
        raise HTTPException(404, "Item not found")
    inv, prop = _inventory(session, item.inventory_id, user)
    try:
        if inv.locked_at:
            raise ValueError("This inventory is signed off, so it can't be changed.")
        if condition not in CONDITIONS:
            raise ValueError("Choose a condition.")
        if photo is not None and photo.filename:
            data, _media, extension = _read_upload(photo, PHOTO_TYPES)
            old = item.photo_file
            item.photo_file, item.photo_sha256 = _store_upload(data, extension, "inventory")
            if old:
                (core.UPLOAD_DIR / old).unlink(missing_ok=True)
    except ValueError as exc:
        return _inventory_page(request, user, session, inv, prop, error=str(exc), status_code=400)
    item.condition, item.notes = condition, notes.strip()[:1000]
    session.add(item)
    session.commit()
    return RedirectResponse(f"/inventories/{inv.id}#item-{item.id}", status_code=303)


@router.post("/inventory-items/{item_id}/delete")
def delete_inventory_item(item_id: int, request: Request, user: User = Depends(current_user),
                          session: Session = Depends(get_session)):
    item = session.get(InventoryItem, item_id)
    if item is None:
        raise HTTPException(404, "Item not found")
    inv, _prop = _inventory(session, item.inventory_id, user)
    if inv.locked_at:
        raise HTTPException(400, "This inventory is signed off, so it can't be changed.")
    if item.photo_file:
        (core.UPLOAD_DIR / item.photo_file).unlink(missing_ok=True)
    session.delete(item)
    session.commit()
    return RedirectResponse(f"/inventories/{inv.id}", status_code=303)


@router.post("/inventories/{inv_id}/lock")
def lock_inventory(inv_id: int, request: Request, user: User = Depends(current_user),
                   session: Session = Depends(get_session)):
    inv, prop = _inventory(session, inv_id, user)
    if not inv.items:
        raise HTTPException(400, "Add at least one item before signing off.")
    if not inv.locked_at:
        inv.locked_at = datetime.now(timezone.utc)
        session.add(inv)
        session.add(EvidenceEntry(property_id=prop.id, occurred_on=inv.conducted_on, category="inspection",
                                  title=f"{KINDS[inv.kind]} inventory signed off",
                                  notes=f"{len(inv.items)} items. Tenants: {inv.tenant_names or 'not recorded'}."))
        session.commit()
        core.flash(request, "Inventory signed off. Download the PDF for you and the tenants to sign.")
    return RedirectResponse(f"/inventories/{inv.id}", status_code=303)


@router.post("/inventories/{inv_id}/delete")
def delete_inventory(inv_id: int, request: Request, user: User = Depends(current_user),
                     session: Session = Depends(get_session)):
    inv, prop = _inventory(session, inv_id, user)
    if inv.locked_at:
        raise HTTPException(400, "Signed-off inventories are kept as evidence, so they can't be deleted.")
    for item in list(inv.items):
        if item.photo_file:
            (core.UPLOAD_DIR / item.photo_file).unlink(missing_ok=True)
        session.delete(item)
    session.delete(inv)
    session.commit()
    core.flash(request, "Draft inventory deleted.")
    return RedirectResponse(f"/properties/{prop.id}/inventories", status_code=303)


@router.get("/inventories/{inv_id}/pdf")
def inventory_pdf_download(inv_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
    from app.inventory import inventory_pdf

    inv, prop = _inventory(session, inv_id, user)
    return Response(inventory_pdf(prop, inv, core.UPLOAD_DIR), media_type="application/pdf", headers={
        **core.PRIVATE_FILE_HEADERS,
        "Content-Disposition": f'inline; filename="{inv.kind.replace("_", "-")}-{inv.conducted_on.isoformat()}.pdf"'})


@router.get("/inventory-items/{item_id}/photo")
def inventory_photo(item_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
    item = session.get(InventoryItem, item_id)
    if item is None or not item.photo_file:
        raise HTTPException(404, "Photo not found")
    _inventory(session, item.inventory_id, user)
    path = core.UPLOAD_DIR / item.photo_file
    if not path.is_file():
        raise HTTPException(404, "Photo not found")
    return FileResponse(path, media_type=core.MEDIA_TYPES.get(path.suffix, "application/octet-stream"),
                        headers={**core.PRIVATE_FILE_HEADERS, "Content-Disposition": "inline"})


# ---------- tenants' emails and sending certificates ----------

def clean_emails(text: str) -> list[str]:
    emails = [e.strip().lower() for e in re.split(r"[,;\s]+", text or "") if e.strip()]
    bad = [e for e in emails if not EMAIL_RE.match(e) or len(e) > 254]
    if bad:
        raise ValueError(f"Check this email address: {bad[0]}")
    if len(emails) > 10:
        raise ValueError("Add up to 10 email addresses.")
    return list(dict.fromkeys(emails))


@router.post("/properties/{property_id}/tenants", response_class=HTMLResponse)
def save_tenant_emails(property_id: int, request: Request, tenant_emails: str = Form(""),
                       user: User = Depends(current_user), session: Session = Depends(get_session)):
    prop = core.get_property(session, property_id, user)
    try:
        emails = clean_emails(tenant_emails)
    except ValueError as exc:
        return core._tenancy_page(request, user, prop, error=str(exc), status_code=400)
    prop.tenant_emails = ", ".join(emails) or None
    session.add(prop)
    session.commit()
    core.flash(request, "Tenants' email addresses saved.")
    return RedirectResponse(f"/properties/{prop.id}/tenancy#tenants", status_code=303)


@router.post("/certificates/{cert_id}/send")
def send_certificate(cert_id: int, request: Request, user: User = Depends(current_user),
                     session: Session = Depends(get_session)):
    cert = core.get_certificate(session, cert_id, user)
    prop = cert.property
    back = f"/properties/{prop.id}#uploaded"
    emails = [e.strip() for e in (prop.tenant_emails or "").split(",") if e.strip()]
    if not emails:
        core.flash(request, "Add your tenants' email addresses first.")
        return RedirectResponse(f"/properties/{prop.id}/tenancy#tenants", status_code=303)
    if not cert.approved or not cert.file_name or not (core.UPLOAD_DIR / cert.file_name).is_file():
        raise HTTPException(400, "Only approved certificates with a file can be sent.")
    if user.is_demo:
        raise HTTPException(400, "Demo accounts can't send emails. Sign up to send certificates to your tenants.")
    key = f"send:{user.id}"
    if send_limiter.retry_after(key):
        raise HTTPException(429, "You've sent a lot of emails in the last hour. Try again later.")
    send_limiter.record_failure(key)
    label = CERT_LABELS[CertType(cert.cert_type)]
    data = (core.UPLOAD_DIR / cert.file_name).read_bytes()
    suffix = Path(cert.file_name).suffix
    landlord = user.name or "Your landlord"
    body = "\n".join([
        "Hello,", "",
        f"{landlord} has sent you a copy of the {label.lower()} for {prop.address}, {prop.postcode}. It's attached.",
        "" if not cert.expiry_date else f"It's valid until {cert.expiry_date.day} {cert.expiry_date:%B %Y}.", "",
        "Please keep it for your records. Reply to this email if you have any questions.", "",
        f"Sent for {landlord} by Keyset.",
    ])
    msg = new_message(", ".join(emails), f"{label} for {prop.address}", body, reply_to=user.email)
    attach(msg, data, f"{cert.cert_type}-{prop.postcode.replace(' ', '')}{suffix}",
           core.MEDIA_TYPES.get(suffix, "application/octet-stream"))
    try:
        send(msg)
    except Exception:
        core.logging.getLogger(__name__).exception("Certificate email failed for user %s", user.id)
        raise HTTPException(502, "The email couldn't be sent just now. Nothing was recorded. Try again in a few minutes.")
    today = date.today()
    if not cert.given_to_tenants_on:
        cert.given_to_tenants_on = today
        session.add(cert)
    session.add(EvidenceEntry(property_id=prop.id, occurred_on=today, category="document",
                              title=f"Sent the {label.lower()} to tenants by email",
                              notes=f"Sent to {', '.join(emails)}.", original_file_name=f"{cert.cert_type}{suffix}",
                              file_sha256=hashlib.sha256(data).hexdigest()))
    session.commit()
    core.flash(request, f"{label} sent to {len(emails)} tenant{'' if len(emails) == 1 else 's'}. "
                        "We've recorded the date and added it to the evidence log.")
    return RedirectResponse(back, status_code=303)


# ---------- set up a property from a certificate ----------

STAGED_PREFIX = "staged-"


@router.get("/start", response_class=HTMLResponse)
def start_page(request: Request, user: User = Depends(current_user)):
    return _page(request, "start.html", {"user": user, "error": "", "staged": None})


@router.post("/start/certificate", response_class=HTMLResponse)
def start_from_certificate(request: Request, file: UploadFile = File(...), user: User = Depends(current_user)):
    try:
        data, media_type, extension = _read_upload(file, core.ALLOWED_TYPES)
    except ValueError as exc:
        return _page(request, "start.html", {"user": user, "error": str(exc), "staged": None}, 400)
    result = extract(data, media_type)
    name = f"{STAGED_PREFIX}{uuid.uuid4().hex}{extension}"
    (core.UPLOAD_DIR / name).write_bytes(data)
    address, postcode = split_address(result.property_address)
    staged = {"file": name, "address": address, "postcode": postcode, "notes": result.notes,
              "extraction": result.to_dict(),
              "has_gas": result.cert_type is CertType.GAS_SAFETY or None}
    request.session["staged_cert"] = {k: v for k, v in staged.items() if k != "notes"}
    return _page(request, "start.html", {"user": user, "error": "", "staged": staged,
                                         "label": CERT_LABELS.get(result.cert_type) if result.cert_type else None})


@router.post("/start/confirm", response_class=HTMLResponse)
def start_confirm(request: Request, address: str = Form(""), postcode: str = Form(""), bedrooms: int = Form(1),
                  occupants: int = Form(1), rent_amount_gbp: float = Form(0), rent_frequency: str = Form("monthly"),
                  has_gas: bool = Form(False), bills_included: bool = Form(False),
                  user: User = Depends(current_user), session: Session = Depends(get_session)):
    staged = request.session.get("staged_cert")
    if not staged or not str(staged.get("file", "")).startswith(STAGED_PREFIX) or \
            not (core.UPLOAD_DIR / staged["file"]).is_file():
        core.flash(request, "That upload has expired. Please upload the certificate again.")
        return RedirectResponse("/start", status_code=303)
    try:
        fields = core.clean_property(address, postcode, bedrooms, occupants, rent_amount_gbp, rent_frequency)
    except ValueError as exc:
        staged_view = {**staged, "address": address, "postcode": postcode, "notes": ""}
        return _page(request, "start.html", {"user": user, "error": str(exc), "staged": staged_view,
                                             "label": None}, 400)
    prop = Property(user_id=user.id, has_gas=has_gas, bills_included=bills_included, **fields)
    session.add(prop)
    session.commit()
    session.refresh(prop)
    old = core.UPLOAD_DIR / staged["file"]
    new_name = f"{uuid.uuid4().hex}{old.suffix}"
    old.rename(core.UPLOAD_DIR / new_name)
    x = staged.get("extraction") or {}

    def d(key):
        try:
            return date.fromisoformat(x[key]) if x.get(key) else None
        except ValueError:
            return None

    cert = Certificate(property_id=prop.id, cert_type=x.get("cert_type") or CertType.GAS_SAFETY.value,
                       issue_date=d("issue_date"), expiry_date=d("expiry_date"), epc_rating=x.get("epc_rating"),
                       outcome=x.get("outcome"), reference=x.get("reference"), file_name=new_name,
                       extracted_by=x.get("method") or "manual", approved=False)
    session.add(cert)
    session.commit()
    session.refresh(cert)
    request.session.pop("staged_cert", None)
    core.flash(request, "Property added. Now check the certificate details.")
    return RedirectResponse(f"/certificates/{cert.id}/review", status_code=303)


def cleanup_staged(upload_dir: Path, older_than_hours: int = 24) -> int:
    """Remove certificate uploads from 'set up from a certificate' that were never confirmed."""
    cutoff = datetime.now().timestamp() - older_than_hours * 3600
    removed = 0
    for path in upload_dir.glob(f"{STAGED_PREFIX}*"):
        if path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    return removed


# ---------- billing ----------

@router.get("/billing", response_class=HTMLResponse)
def billing_page(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    events = session.exec(select(SubscriptionEvent).where(SubscriptionEvent.user_id == user.id)
                          .order_by(SubscriptionEvent.created_at.desc())).all()
    return _page(request, "billing.html", {
        "user": user, "enabled": billing.enabled(), "prices": billing.prices(),
        "info": {i: billing.key_information(i) for i in ("month", "year")}, "events": events[:20],
        "cooling_off": billing.in_cooling_off(user), "refund": billing.refund_pence(user) / 100,
        "days": billing.COOLING_OFF_DAYS,
    })


@router.post("/billing/checkout")
def billing_checkout(request: Request, interval: str = Form("month"), user: User = Depends(current_user)):
    if not billing.enabled():
        raise HTTPException(400, "Payments aren't switched on yet. You won't be charged.")
    if interval not in ("month", "year"):
        raise HTTPException(400, "Choose monthly or yearly.")
    if user.plan_status in ("active", "cancelling", "past_due"):
        core.flash(request, "You already have a subscription.")
        return RedirectResponse("/billing", status_code=303)
    try:
        url = billing.create_checkout(user, interval, core.public_url(request, "/billing?done=1"),
                                      core.public_url(request, "/billing"))
    except Exception:
        core.logging.getLogger(__name__).exception("Stripe checkout failed")
        raise HTTPException(502, "We couldn't reach the payment service. You haven't been charged. Try again soon.")
    return RedirectResponse(url, status_code=303)


@router.post("/billing/cancel")
def billing_cancel(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    try:
        message = billing.cancel(session, user)
    except Exception:
        core.logging.getLogger(__name__).exception("Stripe cancel failed")
        raise HTTPException(502, "We couldn't reach the payment service, so nothing has changed yet. Try again in a few "
                                 "minutes, or email us and we'll cancel it for you.")
    core.flash(request, message)
    return RedirectResponse("/billing", status_code=303)


@router.post("/billing/webhook")
async def billing_webhook(request: Request, session: Session = Depends(get_session)):
    secret = core.os.getenv("STRIPE_WEBHOOK_SECRET", "")
    payload = await request.body()
    if not secret or not billing.verify_signature(payload, request.headers.get("stripe-signature", ""), secret):
        return JSONResponse({"error": "invalid signature"}, status_code=400)
    try:
        event = json.loads(payload)
    except ValueError:
        return JSONResponse({"error": "invalid payload"}, status_code=400)
    try:
        outcome = billing.handle_event(session, event)
    except billing.RetryLater:
        session.rollback()
        return JSONResponse({"retry": True}, status_code=503)  # Stripe sends it again shortly
    except Exception as exc:
        session.rollback()
        alert_owner("A Stripe payment event couldn't be processed",
                    f"Event {event.get('id')} ({event.get('type')}) failed: {type(exc).__name__}: {exc}\n"
                    "Stripe will retry it for up to 3 days. Check the Render logs.", key=f"webhook-{event.get('type')}")
        raise
    return JSONResponse({"received": True, "outcome": outcome})


@router.post("/billing/portal")
def billing_portal(request: Request, user: User = Depends(current_user)):
    """Stripe's page for updating the card or downloading invoices."""
    if not billing.enabled() or not user.stripe_customer_id:
        core.flash(request, "There's no card on file yet.")
        return RedirectResponse("/billing", status_code=303)
    try:
        url = billing.create_portal(user, core.public_url(request, "/billing"))
    except Exception:
        core.logging.getLogger(__name__).exception("Stripe portal failed")
        raise HTTPException(502, "We couldn't reach the payment service. Nothing has changed. Try again soon.")
    return RedirectResponse(url, status_code=303)


def property_counts(session: Session, prop: Property) -> dict:
    """Small numbers for the property page's section links."""
    open_repairs = sum(1 for r in prop.repairs if next_step(r))
    invs = session.exec(select(Inventory.id).where(Inventory.property_id == prop.id)).all()
    return {"open_repairs": open_repairs, "inventories": len(invs)}
