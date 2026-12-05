"""Аргументы инструментов MCP ЮKassa и разбор их ответов.

Форматы сверены с tools/list и живыми ответами сервера для хакатона (5 декабря 2026):
- create_payment принимает amount, description, receipt, save_payment_method,
  payment_method_id. Полей confirmation, capture и metadata нет: сервер сам
  создает платеж с редиректом и возвращает confirmation_url;
- create_invoice принимает amount, cart, expires_at, description, receipt
  и возвращает url страницы счета;
- get_payment и get_invoice принимают id.
Метаданных нет, поэтому связь с черновиком держим в своей базе по id операции,
а номер черновика пишем в описание: по нему ночная сверка находит операции агента.
"""
from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from app.payments.receipt import money_str

MAX_DESCRIPTION = 128
DRAFT_TAG = re.compile(r"#([0-9a-f]{12})\s*$")


def payment_description(draft: dict, line: dict) -> str:
    """Описание видно родителю на странице оплаты. Номер черновика в конце нужен для сверки."""
    tag = f" #{draft['id']}"
    return draft["title"][: MAX_DESCRIPTION - len(tag)] + tag


def draft_id_from_description(description: Optional[str]) -> Optional[str]:
    match = DRAFT_TAG.search(description or "")
    return match.group(1) if match else None


def _money(amount: Decimal) -> dict:
    return {"value": money_str(amount), "currency": "RUB"}


def payment_args(amount: Decimal, description: str, receipt: dict) -> dict:
    return {
        "amount": _money(amount),
        "description": description,
        "receipt": receipt,
        "save_payment_method": "none",
    }


def invoice_args(amount: Decimal, description: str, receipt: dict, expires_at: datetime) -> dict:
    return {
        "amount": _money(amount),
        "cart": [{"description": receipt["items"][0]["description"], "price": _money(amount), "quantity": 1}],
        "expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "description": description,
        "receipt": receipt,
    }


def confirmation_url(result: dict) -> Optional[str]:
    """Ссылка для родителя: confirmation_url у платежа, url у счета."""
    url = result.get("confirmation_url") or result.get("url")
    if url:
        return url
    confirmation = result.get("confirmation") or {}
    return confirmation.get("confirmation_url")


def amount_of(obj: dict) -> Optional[str]:
    amount = obj.get("amount") or {}
    return amount.get("value")


def invoice_status(invoice: dict) -> str:
    """Счет считается оплаченным, только если ЮKassa вернула статус succeeded."""
    details = invoice.get("payment_details") or {}
    if details.get("status") == "succeeded":
        return "succeeded"
    status = invoice.get("status", "unknown")
    return "canceled" if status in ("canceled", "expired") else status


def invoice_payment_id(invoice: dict) -> Optional[str]:
    """Платеж по счету, если сервер его отдает. Нужен только для поиска чека."""
    details = invoice.get("payment_details") or {}
    return details.get("id") or invoice.get("payment_id")


def invoice_amount(invoice: dict) -> Optional[str]:
    if amount_of(invoice):
        return amount_of(invoice)
    cart = invoice.get("cart") or []
    if not cart:
        return None
    total = sum(Decimal(str(i["price"]["value"])) * Decimal(str(i.get("quantity", 1))) for i in cart)
    return str(total)


def receipt_status(receipts: Any) -> Optional[str]:
    items = receipts.get("items") if isinstance(receipts, dict) else None
    if not items:
        return None
    statuses = {r.get("status") for r in items}
    if "canceled" in statuses:
        return "canceled"
    if "pending" in statuses:
        return "pending"
    return "succeeded"
