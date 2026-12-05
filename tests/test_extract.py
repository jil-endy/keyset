from datetime import date

import pytest

from app.extract import extract, extract_from_text, parse_ai_json, parse_date, pdf_text
from app.rules import CertType


@pytest.mark.parametrize("raw,expected", [
    ("15/01/2026", date(2026, 1, 15)),
    ("15-01-26", date(2026, 1, 15)),
    ("2026-01-15", date(2026, 1, 15)),
    ("15 January 2026", date(2026, 1, 15)),
    ("3rd Mar 2020", date(2020, 3, 3)),
    ("31/02/2026", None),
])
def test_parse_date_uk_formats(raw, expected):
    assert parse_date(raw) == expected


def test_gas_pdf_text_rules(gas_pdf):
    result = extract_from_text(pdf_text(gas_pdf))
    assert result.cert_type is CertType.GAS_SAFETY
    assert result.issue_date == date(2026, 1, 15)
    assert result.expiry_date == date(2027, 1, 14)
    assert result.reference == "GSR-2026-88412"


def test_epc_text_rules(epc_text):
    result = extract_from_text(epc_text)
    assert result.cert_type is CertType.EPC
    assert result.issue_date == date(2020, 3, 3)
    assert result.expiry_date == date(2030, 3, 2)
    assert result.epc_rating == "D"


def test_unknown_document_asks_for_type():
    result = extract_from_text("Invoice for boiler service, total 120 pounds")
    assert result.cert_type is None
    assert "choose the type" in result.notes


def test_parse_ai_json_handles_wrapped_output():
    raw = 'Here you go:\n{"cert_type": "eicr", "issue_date": "2023-05-02", "expiry_date": "2028-05-01", "epc_rating": null, "reference": "EICR-77", "property_address": null}'
    result = parse_ai_json(raw)
    assert result.cert_type is CertType.EICR
    assert result.expiry_date == date(2028, 5, 1)
    assert result.method == "ai"


def test_falls_back_without_api_key(gas_pdf, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    result = extract(gas_pdf, "application/pdf")
    assert result.method == "text_rules"
    assert "API" not in result.notes  # no developer jargon shown to landlords


def test_photo_without_api_key_asks_for_manual_entry(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    result = extract(b"\x89PNG fake", "image/png")
    assert result.cert_type is None
    assert "by hand" in result.notes
