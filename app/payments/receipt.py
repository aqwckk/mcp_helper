"""Сборка данных чека (54-ФЗ) для create_payment, create_invoice и create_refund.

Чек собирает только код по профилю школы из настроек. Модель не передает
ставку НДС, систему налогообложения или признаки расчета: ошибка в них
сделала бы чек некорректным, а проверить ее на глаз владелец не сможет.

Требования взяты из справочника MCP-сервера ЮKassa для хакатона:
- measure обязателен, единственное значение piece;
- quantity: целое положительное число;
- description: от 1 до 128 символов;
- не более 100 позиций;
- customer: email или телефон в формате E.164 без плюса.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

MAX_ITEMS = 100
MAX_DESCRIPTION = 128
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ReceiptError(ValueError):
    """Данные чека не прошли проверку. Текст ошибки понятен человеку и модели."""


def money(value: Decimal | int | str) -> Decimal:
    """Сумма в рублях с точностью до копейки."""
    amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if amount <= 0:
        raise ReceiptError("Сумма должна быть больше нуля")
    return amount


def money_str(value: Decimal) -> str:
    return f"{money(value):.2f}"


def normalize_phone(phone: str) -> str:
    """+7 (900) 000-00-01 -> 79000000001. Российские 8XXXXXXXXXX приводятся к 7XXXXXXXXXX."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    if len(digits) < 11 or len(digits) > 15:
        raise ReceiptError("Телефон покупателя должен быть в формате E.164, например 79000000000")
    return digits


@dataclass(frozen=True)
class FiscalProfile:
    tax_system_code: int
    vat_code: int
    payment_subject: str = "service"
    payment_mode: str = "full_prepayment"

    @classmethod
    def from_settings(cls, settings) -> "FiscalProfile":
        return cls(
            tax_system_code=settings.receipt_tax_system_code,
            vat_code=settings.receipt_vat_code,
            payment_subject=settings.receipt_payment_subject,
            payment_mode=settings.receipt_payment_mode,
        )


@dataclass(frozen=True)
class ReceiptLine:
    description: str
    unit_price: Decimal
    quantity: int = 1

    @property
    def total(self) -> Decimal:
        return money(self.unit_price) * self.quantity


def build_customer(email: Optional[str] = None, phone: Optional[str] = None) -> dict:
    if email and _EMAIL_RE.match(email.strip()):
        return {"email": email.strip()}
    if phone:
        return {"phone": normalize_phone(phone)}
    raise ReceiptError("Для чека нужен email или телефон покупателя")


def build_receipt(
    profile: FiscalProfile,
    lines: list[ReceiptLine],
    email: Optional[str] = None,
    phone: Optional[str] = None,
) -> dict:
    if not lines:
        raise ReceiptError("В чеке должна быть хотя бы одна позиция")
    if len(lines) > MAX_ITEMS:
        raise ReceiptError(f"В чеке не может быть больше {MAX_ITEMS} позиций")

    items = []
    for line in lines:
        description = (line.description or "").strip()
        if not 1 <= len(description) <= MAX_DESCRIPTION:
            raise ReceiptError(f"Название позиции должно быть от 1 до {MAX_DESCRIPTION} символов")
        if not isinstance(line.quantity, int) or line.quantity < 1:
            raise ReceiptError("Количество в чеке должно быть целым положительным числом")
        items.append(
            {
                "description": description,
                "amount": {"value": money_str(line.unit_price), "currency": "RUB"},
                "vat_code": profile.vat_code,
                "quantity": line.quantity,
                "measure": "piece",
                "payment_subject": profile.payment_subject,
                "payment_mode": profile.payment_mode,
            }
        )

    return {
        "customer": build_customer(email=email, phone=phone),
        "items": items,
        "internet": True,
        "tax_system_code": profile.tax_system_code,
    }


def receipt_total(receipt: dict) -> Decimal:
    """Итог чека. Должен совпадать с суммой операции, иначе ЮKassa отклонит запрос."""
    return sum(
        (Decimal(item["amount"]["value"]) * item["quantity"] for item in receipt["items"]),
        Decimal("0.00"),
    )
