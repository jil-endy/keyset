from datetime import date

from app.rules import CertType, Status, add_years, check_certificate, required_certs

TODAY = date(2026, 11, 24)


def test_gas_expiry_defaults_to_one_year():
    r = check_certificate(CertType.GAS_SAFETY, date(2026, 6, 1), None, today=TODAY)
    assert r.expiry == date(2027, 6, 1)
    assert r.status is Status.OK


def test_stated_expiry_wins():
    r = check_certificate(CertType.EICR, date(2022, 1, 1), date(2026, 12, 10), outcome="satisfactory", today=TODAY)
    assert r.expiry == date(2026, 12, 10)
    assert r.status is Status.DUE_SOON


def test_expired():
    r = check_certificate(CertType.GAS_SAFETY, date(2025, 10, 1), None, today=TODAY)
    assert r.status is Status.EXPIRED


def test_missing_when_no_dates():
    assert check_certificate(CertType.EPC, None, None, today=TODAY).status is Status.MISSING


def test_epc_below_e_fails_standard():
    r = check_certificate(CertType.EPC, date(2024, 1, 1), None, epc_rating="F", today=TODAY)
    assert r.status is Status.FAILS_STANDARD


def test_leap_day_rolls_to_28_feb():
    assert add_years(date(2024, 2, 29), 1) == date(2025, 2, 28)


def test_gas_only_required_when_property_has_gas():
    assert CertType.GAS_SAFETY in required_certs(True)
    assert CertType.GAS_SAFETY not in required_certs(False)
