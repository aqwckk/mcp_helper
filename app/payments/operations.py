"""Аргументы инструментов MCP ЮKassa и разбор их ответов.

Формат повторяет API ЮKassa v3, на котором построен MCP-сервер. Схемы сверяются
с tools/list при подключении (см. scripts/mcp_tools.py), поэтому все, что
зависит от формата, собрано здесь.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from app.payments.receipt import money_str

MAX_DESCRIPTION = 128


def payment_description(draft: dict, line: dict) -> str:
    """Описание видно родителю на странице оплаты. Номер черновика нужен для сверки."""
    text = f"{draft['title']} #{draft['id']}"
    return text[:MAX_DESCRIPTION]


def _metadata(draft_id: str, line_ref: str) -> dict:
    return {"agent_draft_id": draft_id, "agent_line_ref": line_ref}


def payment_args(
    amount: Decimal, description: str, receipt: dict, return_url: str, draft_id: str, line_ref: str
) -> dict:
    return {
        "amount": {"value": money_str(amount), "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": return_url},
        "description": description,
        "metadata": _metadata(draft_id, line_ref),
        "receipt": receipt,
        "save_payment_method": "none",
    }


def invoice_args(
    amount: Decimal,
    description: str,
    receipt: dict,
    expires_at: datetime,
    draft_id: str,
    line_ref: str,
) -> dict:
    value = {"value": money_str(amount), "currency": "RUB"}
    return {
        "payment_data": {
            "amount": value,
            "capture": True,
            "description": description,
            "receipt": receipt,
            "metadata": _metadata(draft_id, line_ref),
        },
        "cart": [{"description": receipt["items"][0]["description"], "price": value, "quantity": 1}],
        "delivery_method_data": {"type": "self"},
        "expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "description": description,
        "metadata": _metadata(draft_id, line_ref),
    }


def confirmation_url(result: dict) -> Optional[str]:
    confirmation = result.get("confirmation") or {}
    if confirmation.get("confirmation_url"):
        return confirmation["confirmation_url"]
    delivery = result.get("delivery_method") or {}
    return delivery.get("url")


def amount_of(obj: dict) -> Optional[str]:
    amount = obj.get("amount") or {}
    return amount.get("value")


def invoice_status(invoice: dict) -> str:
    """Счет считается оплаченным, только если оплачен связанный платеж."""
    details = invoice.get("payment_details") or {}
    if details.get("status") == "succeeded":
        return "succeeded"
    status = invoice.get("status", "unknown")
    return "canceled" if status in ("canceled", "expired") else "pending" if status == "pending" else status


def invoice_payment_id(invoice: dict) -> Optional[str]:
    return (invoice.get("payment_details") or {}).get("id")


def invoice_amount(invoice: dict) -> Optional[str]:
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
