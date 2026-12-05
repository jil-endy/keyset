import io

import pytest


def make_pdf(lines: list[str]) -> bytes:
    """Build a simple text PDF, like a certificate exported from engineer software."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for line in lines:
        c.drawString(50, y, line)
        y -= 20
    c.save()
    return buf.getvalue()


@pytest.fixture
def gas_pdf() -> bytes:
    return make_pdf([
        "Landlord Gas Safety Record (CP12)",
        "Gas Safe Register engineer: 123456",
        "Certificate number: GSR-2026-88412",
        "Property: 14 Elm Road, London NW4 3AB",
        "Date of inspection: 15/01/2026",
        "Next inspection due: 14/01/2027",
    ])


@pytest.fixture
def epc_text() -> str:
    return (
        "Energy Performance Certificate\n"
        "Date of assessment: 3 March 2020\n"
        "Valid until: 2 March 2030\n"
        "Current energy rating is D\n"
        "Certificate number: 0310-2846-7390-2020-0123\n"
    )
