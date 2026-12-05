"""Check-in and check-out inventories: rooms, items, condition and dated, fingerprinted photos."""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date
from html import escape
from pathlib import Path

from app.models import Inventory, InventoryItem, Property

KINDS = {"check_in": "Check-in", "check_out": "Check-out"}
CONDITIONS = {
    "excellent": "Excellent",
    "good": "Good",
    "fair": "Fair",
    "poor": "Poor",
    "damaged": "Damaged",
    "missing": "Missing",
}
CONDITION_RANK = {key: i for i, key in enumerate(CONDITIONS)}
ROOM_SUGGESTIONS = ["Hallway", "Living room", "Kitchen", "Bedroom 1", "Bedroom 2", "Bathroom", "Garden", "Meters"]
PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp"}


@dataclass(frozen=True)
class Change:
    room: str
    item: str
    before: InventoryItem | None
    after: InventoryItem | None

    @property
    def kind(self) -> str:
        if self.before is None:
            return "new"
        if self.after is None:
            return "not_checked"
        return "worse" if CONDITION_RANK[self.after.condition] > CONDITION_RANK[self.before.condition] else "same"


def _key(item: InventoryItem) -> tuple[str, str]:
    return " ".join(item.room.lower().split()), " ".join(item.item.lower().split())


def compare(check_in: Inventory, check_out: Inventory) -> list[Change]:
    """Every item from either inventory, matched by room and item name; worse conditions first."""
    before = {_key(i): i for i in check_in.items}
    after = {_key(i): i for i in check_out.items}
    changes = [Change((after.get(k) or before.get(k)).room, (after.get(k) or before.get(k)).item,
                      before.get(k), after.get(k)) for k in {**before, **after}]
    order = {"worse": 0, "not_checked": 1, "new": 2, "same": 3}
    return sorted(changes, key=lambda c: (order[c.kind], c.room.lower(), c.item.lower()))


def rooms(inv: Inventory) -> list[tuple[str, list[InventoryItem]]]:
    grouped: dict[str, list[InventoryItem]] = {}
    for item in sorted(inv.items, key=lambda i: i.id or 0):
        grouped.setdefault(item.room, []).append(item)
    return list(grouped.items())


def inventory_pdf(prop: Property, inv: Inventory, upload_dir: Path) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    body = styles["BodyText"]
    buf = io.BytesIO()
    title = f"{KINDS.get(inv.kind, 'Inventory')} inventory: {prop.address}"
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=16 * mm,
                            bottomMargin=16 * mm, title=title)
    when = inv.conducted_on
    story = [Paragraph(escape(title), styles["Title"]),
             Paragraph(f"{escape(prop.postcode)}. Carried out {when.day} {when:%B %Y}." +
                       (f" Tenants: {escape(inv.tenant_names)}." if inv.tenant_names else ""), body)]
    if inv.locked_at:
        story.append(Paragraph(f"Signed off {inv.locked_at:%d %b %Y %H:%M} UTC. It can't be changed after "
                               "sign-off.", body))
    if inv.notes:
        story.append(Paragraph(escape(inv.notes), body))
    story.append(Spacer(1, 5 * mm))
    for room, items in rooms(inv):
        story.append(Paragraph(escape(room), styles["Heading2"]))
        rows = [["Item", "Condition", "Notes", "Photo"]]
        for item in items:
            photo = ""
            path = upload_dir / (item.photo_file or "")
            if item.photo_file and path.is_file():
                try:
                    img = Image(str(path))
                    ratio = img.imageHeight / float(img.imageWidth or 1)
                    img.drawWidth, img.drawHeight = 40 * mm, min(40 * mm * ratio, 60 * mm)
                    photo = img
                except Exception:  # an unreadable image shouldn't stop the whole PDF
                    photo = "Photo attached"
            note = escape(item.notes)
            if item.photo_sha256:
                note += f"<br/><font size=6>Photo SHA-256: {item.photo_sha256}</font>"
            rows.append([Paragraph(escape(item.item), body), CONDITIONS.get(item.condition, item.condition),
                         Paragraph(note, body), photo])
        table = Table(rows, colWidths=[40 * mm, 22 * mm, 74 * mm, 42 * mm], repeatRows=1)
        table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d5dfdc")),
                                   ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef3f1")),
                                   ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story += [table, Spacer(1, 4 * mm)]
    if not inv.items:
        story.append(Paragraph("No items recorded.", body))
    story += [Spacer(1, 10 * mm), Paragraph("Landlord signature: ____________________   Date: ____________", body),
              Spacer(1, 6 * mm), Paragraph("Tenant signature: ______________________   Date: ____________", body)]
    doc.build(story)
    return buf.getvalue()


def latest_check_in(inventories: list[Inventory], before: date | None = None) -> Inventory | None:
    signed = [i for i in inventories if i.kind == "check_in" and i.locked_at
              and (before is None or i.conducted_on <= before)]
    return max(signed, key=lambda i: (i.conducted_on, i.id or 0), default=None)
