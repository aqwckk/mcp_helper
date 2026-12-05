from decimal import Decimal

import pytest

from app.payments.receipt import (
    FiscalProfile,
    ReceiptError,
    ReceiptLine,
    build_receipt,
    normalize_phone,
    receipt_total,
)

PROFILE = FiscalProfile(tax_system_code=2, vat_code=1)


def test_receipt_matches_hackathon_spec():
    receipt = build_receipt(PROFILE, [ReceiptLine("Абонемент 8 занятий", Decimal("4800"))], email="a@example.test")
    item = receipt["items"][0]
    assert receipt["customer"] == {"email": "a@example.test"}
    assert receipt["internet"] is True
    assert receipt["tax_system_code"] == 2
    assert item["measure"] == "piece"
    assert item["quantity"] == 1
    assert item["vat_code"] == 1
    assert item["amount"] == {"value": "4800.00", "currency": "RUB"}
    assert item["payment_subject"] == "service"
    assert item["payment_mode"] == "full_prepayment"
    assert receipt_total(receipt) == Decimal("4800.00")


def test_phone_is_normalized_to_e164_without_plus():
    assert normalize_phone("+7 (901) 000-00-02") == "79010000002"
    assert normalize_phone("8 901 000 00 02") == "79010000002"


def test_phone_used_when_email_missing():
    receipt = build_receipt(PROFILE, [ReceiptLine("Сбор", Decimal("100"))], phone="+79010000002")
    assert receipt["customer"] == {"phone": "79010000002"}


@pytest.mark.parametrize(
    "line,kwargs",
    [
        (ReceiptLine("", Decimal("100")), {"email": "a@example.test"}),
        (ReceiptLine("x" * 129, Decimal("100")), {"email": "a@example.test"}),
        (ReceiptLine("Ок", Decimal("0")), {"email": "a@example.test"}),
        (ReceiptLine("Ок", Decimal("100"), quantity=0), {"email": "a@example.test"}),
        (ReceiptLine("Ок", Decimal("100")), {}),
    ],
)
def test_invalid_receipts_rejected(line, kwargs):
    with pytest.raises(ReceiptError):
        build_receipt(PROFILE, [line], **kwargs)
