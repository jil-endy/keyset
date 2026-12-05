"""Erasing an account and everything in it (used by "Delete my account" and demo clean-up)."""

from __future__ import annotations

from pathlib import Path

from sqlmodel import Session, select

from app.models import (AssistantMessage, EvidenceEntry, Inventory, PasswordResetToken, Property, RentPayment,
                        RepairRequest, SubscriptionEvent, Transaction, User)


def erase_user(session: Session, user: User, upload_dir: Path) -> None:
    files = []
    for model in (Transaction, SubscriptionEvent):
        for row in session.exec(select(model).where(model.user_id == user.id)).all():
            session.delete(row)
    session.flush()
    for prop in session.exec(select(Property).where(Property.user_id == user.id)).all():
        for cert in list(prop.certificates):
            if cert.file_name:
                files.append(upload_dir / cert.file_name)
            session.delete(cert)
        for check in list(prop.right_to_rent):
            session.delete(check)
        for model in (RentPayment, RepairRequest):
            for row in session.exec(select(model).where(model.property_id == prop.id)).all():
                session.delete(row)
        for inv in session.exec(select(Inventory).where(Inventory.property_id == prop.id)).all():
            for item in list(inv.items):
                if item.photo_file:
                    files.append(upload_dir / item.photo_file)
                session.delete(item)
            session.delete(inv)
        for entry in session.exec(select(EvidenceEntry).where(EvidenceEntry.property_id == prop.id)).all():
            if entry.file_name:
                files.append(upload_dir / entry.file_name)
            session.delete(entry)
        session.delete(prop)
    for token in session.exec(select(PasswordResetToken).where(PasswordResetToken.user_id == user.id)).all():
        session.delete(token)
    for message in session.exec(select(AssistantMessage).where(AssistantMessage.user_id == user.id)).all():
        session.delete(message)
    session.delete(user)
    session.commit()
    for path in files:
        path.unlink(missing_ok=True)
