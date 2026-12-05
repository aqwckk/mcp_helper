"""Демо-CRM на JSON-файле: вторая «школа» для проверки подключения и для тестов.

Даты в файле заданы относительно сегодняшнего дня (days_ago), поэтому
данные не устаревают. Записи (продления, оплаты, уведомления) хранятся в памяти.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Optional

from app.crm.base import Contact, Group, PriceItem, Student, SubscriptionInfo


def _ago(today: date, days: Optional[int]) -> Optional[date]:
    return None if days is None else today - timedelta(days=days)


class DemoCRM:
    name = "demo"

    def __init__(self, data: dict, today: Optional[date] = None) -> None:
        self._today = today
        self._data = data
        self.renewals: list[dict] = []
        self.payments: list[dict] = []
        self.notifications: list[dict] = []

    @classmethod
    def from_file(cls, path: str, today: Optional[date] = None) -> "DemoCRM":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")), today=today)

    def today(self) -> date:
        return self._today or date.today()

    def _student(self, raw: dict) -> Student:
        today = self.today()
        sub_raw = raw.get("subscription")
        subscription = None
        if sub_raw:
            subscription = SubscriptionInfo(
                type_id=str(sub_raw["type_id"]),
                name=sub_raw["name"],
                sessions_total=sub_raw.get("sessions_total"),
                sessions_remaining=sub_raw.get("sessions_remaining"),
                valid_from=_ago(today, sub_raw.get("valid_from_days_ago")),
                valid_until=_ago(today, sub_raw.get("valid_until_days_ago")),
                status=sub_raw.get("status", "active"),
                price=Decimal(str(sub_raw["price"])) if sub_raw.get("price") is not None else None,
            )
        contact = raw.get("contact", {})
        groups = {g["id"]: g["name"] for g in self._data.get("groups", [])}
        return Student(
            id=str(raw["id"]),
            name=raw["name"],
            group_id=raw.get("group_id"),
            group_name=groups.get(raw.get("group_id")),
            contact=Contact(contact.get("parent_name", ""), contact.get("email"), contact.get("phone")),
            joined_on=_ago(today, raw.get("joined_days_ago")),
            subscription=subscription,
            has_prepaid_next=bool(raw.get("has_prepaid_next")),
            visits=tuple(sorted(today - timedelta(days=d) for d in raw.get("visits_days_ago", []))),
            debt=Decimal(str(raw.get("debt", "0"))),
            is_frozen=bool(raw.get("is_frozen")),
        )

    async def list_students(self) -> list[Student]:
        return [self._student(s) for s in self._data.get("students", [])]

    async def get_student(self, student_id: str) -> Optional[Student]:
        for raw in self._data.get("students", []):
            if str(raw["id"]) == str(student_id):
                return self._student(raw)
        return None

    async def price_list(self) -> list[PriceItem]:
        return [
            PriceItem(
                id=str(p["id"]),
                name=p["name"],
                price=Decimal(str(p["price"])),
                sessions=p.get("sessions"),
                valid_days=p.get("valid_days"),
                category=p.get("category", "group"),
            )
            for p in self._data.get("price_list", [])
        ]

    async def list_groups(self) -> list[Group]:
        students = self._data.get("students", [])
        return [
            Group(
                id=g["id"],
                name=g["name"],
                student_ids=tuple(str(s["id"]) for s in students if s.get("group_id") == g["id"]),
            )
            for g in self._data.get("groups", [])
        ]

    async def apply_renewal(self, student_id: str, price_item_id: str, amount: Decimal, payment_id: str) -> str:
        self.renewals.append(
            {"student_id": student_id, "price_item_id": price_item_id, "amount": amount, "payment_id": payment_id}
        )
        return f"demo-renewal-{len(self.renewals)}"

    async def record_payment(self, student_id: str, description: str, amount: Decimal, payment_id: str) -> str:
        self.payments.append(
            {"student_id": student_id, "description": description, "amount": amount, "payment_id": payment_id}
        )
        return f"demo-payment-{len(self.payments)}"

    async def notify_parent(self, student_id: str, title: str, text: str, url: Optional[str]) -> bool:
        self.notifications.append({"student_id": student_id, "title": title, "text": text, "url": url})
        return True
