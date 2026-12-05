"""PDF compliance report for a landlord's properties, to share with a lender, agent, council or insurer."""

from __future__ import annotations

import io
from datetime import date

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from html import escape

from app.compliance import latest_certificate, overall_status, property_checks
from app.models import Property, User
from app.rules import CERT_LABELS, Status
from app.tenancy import legal_checks, register_info

INK = colors.HexColor("#16302c")
MUTED = colors.HexColor("#41544f")
LINE = colors.HexColor("#d5dfdc")
STATUS_COLOURS = {
    Status.OK: colors.HexColor("#0e6655"),
    Status.DUE_SOON: colors.HexColor("#9a5b00"),
}
BAD = colors.HexColor("#b3261e")
STATUS_TEXT = {
    "ok": "Valid", "due_soon": "Due soon", "expired": "Expired", "overdue": "Overdue",
    "missing": "Missing", "needs_details": "Details needed", "fails_standard": "Failed",
}


def _d(day: date | None) -> str:
    return f"{day.day} {day:%b %Y}" if day else "Not recorded"


def _styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("t", parent=base["Title"], fontName="Helvetica-Bold", fontSize=20, leading=24,
                                textColor=INK, alignment=TA_LEFT, spaceAfter=4),
        "h2": ParagraphStyle("h2", parent=base["Heading2"], fontName="Helvetica-Bold", fontSize=13, leading=16,
                             textColor=INK, spaceBefore=10, spaceAfter=4),
        "body": ParagraphStyle("b", parent=base["BodyText"], fontName="Helvetica", fontSize=9.5, leading=13,
                               textColor=INK),
        "muted": ParagraphStyle("m", parent=base["BodyText"], fontName="Helvetica", fontSize=8.5, leading=11,
                                textColor=MUTED),
        "cell": ParagraphStyle("c", parent=base["BodyText"], fontName="Helvetica", fontSize=8.5, leading=11,
                               textColor=INK),
    }


def _status_cell(status: Status, styles, text: str | None = None) -> Paragraph:
    colour = STATUS_COLOURS.get(status, BAD)
    return Paragraph(f'<font color="{colour.hexval()}"><b>{escape(text or STATUS_TEXT[status.value])}</b></font>',
                     styles["cell"])


def _table(rows, widths):
    t = Table(rows, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5),
        ("TEXTCOLOR", (0, 0), (-1, 0), MUTED),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, INK),
        ("LINEBELOW", (0, 1), (-1, -1), 0.4, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
    ]))
    return t


def build_report(user: User, props: list[Property], today: date | None = None) -> bytes:
    today = today or date.today()
    s = _styles()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm,
                            bottomMargin=16 * mm, title="Rental compliance report", author="Keyset")
    story = [Paragraph("Rental compliance report", s["title"]),
             Paragraph(escape(f"{user.name or user.email} · {len(props)} propert{'y' if len(props) == 1 else 'ies'} · "
                              f"generated {_d(today)}"), s["muted"]),
             Spacer(1, 6)]

    statuses = [overall_status(property_checks(p, today) + legal_checks(p, today)) for p in props]
    ok = sum(1 for st in statuses if st is Status.OK)
    story.append(Paragraph(f"{ok} of {len(props)} properties have everything up to date." if props
                           else "No properties recorded yet.", s["body"]))

    width = A4[0] - 36 * mm
    for p, status in zip(props, statuses):
        block = [Paragraph(escape(f"{p.address}, {p.postcode}"), s["h2"])]
        info = register_info(p)
        facts = [f"Overall: {STATUS_TEXT[status.value]}"]
        if p.registration_number:
            facts.append(f"Property registration number {p.registration_number}")
        elif info and info.get("deadline"):
            facts.append(f"Landlord register deadline {_d(info['deadline'])} ({info['name']})")
        if p.hmo_licence_number:
            facts.append(f"HMO licence {p.hmo_licence_number}")
        block.append(Paragraph(escape(" · ".join(facts)), s["muted"]))
        block.append(Spacer(1, 4))

        rows = [["Certificate", "Status", "Expires", "Reference"]]
        for c in property_checks(p, today):
            latest = latest_certificate(p, c.cert_type)
            label = CERT_LABELS[c.cert_type]
            if latest and latest.epc_rating:
                label += f" (rating {latest.epc_rating})"
            rows.append([Paragraph(escape(label), s["cell"]), _status_cell(c.status, s),
                         Paragraph(_d(c.expiry), s["cell"]),
                         Paragraph(escape((latest.reference if latest else None) or "-"), s["cell"])])
        block.append(_table(rows, [width * 0.42, width * 0.16, width * 0.18, width * 0.24]))

        checks = legal_checks(p, today)
        if checks:
            rows = [["Tenancy check", "Status", "Detail"]]
            for c in checks:
                text = c.ok_label if c.status is Status.OK else None
                rows.append([Paragraph(escape(c.label), s["cell"]), _status_cell(c.status, s, text),
                             Paragraph(escape(c.message), s["cell"])])
            block.append(Spacer(1, 6))
            block.append(_table(rows, [width * 0.3, width * 0.16, width * 0.54]))
        story.append(KeepTogether(block))

    story += [Spacer(1, 14), Paragraph(
        "Produced by Keyset from the landlord's own records. Dates and statuses depend on the information "
        "entered and on current GOV.UK guidance. This report is a record-keeping summary, not legal advice or a "
        "certificate of compliance.", s["muted"])]
    doc.build(story)
    return buf.getvalue()
