"""Адаптер CRM «Сияние»: блок /api/agent/* бэкенда, ключ в заголовке X-Agent-Key.

Чтение идет одним запросом сводки; запись (продление, оплата сбора, уведомление)
идемпотентна на стороне CRM по payment_id.
"""
from __future__ import annotations

import time as _time
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from app.crm.base import Contact, CRMError, Group, PriceItem, Student, SubscriptionInfo

STATUS = {"active": "active", "expired": "expired", "used": "used_up", "frozen": "frozen"}
CACHE_SECONDS = 30


def _date(value: Optional[str]) -> Optional[date]:
    return date.fromisoformat(value[:10]) if value else None


def _first_name(full_name: str) -> str:
    # В CRM имя ребенка хранится как «Фамилия Имя»
    parts = (full_name or "").split()
    return parts[1] if len(parts) >= 2 else (parts[0] if parts else "")


class SiyanieCRM:
    name = "siyanie"

    def __init__(self, base_url: str, agent_key: str, timezone: str, timeout: float = 20.0,
                 transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        if not agent_key:
            raise CRMError("Не задан SIYANIE_AGENT_KEY")
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), headers={"X-Agent-Key": agent_key}, timeout=timeout, transport=transport
        )
        self._tz = ZoneInfo(timezone)
        self._cache: Optional[tuple[float, list[Student]]] = None

    def today(self) -> date:
        return datetime.now(self._tz).date()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = await self._client.request(method, f"/api/agent{path}", **kwargs)
        except httpx.HTTPError as exc:
            raise CRMError(f"{type(exc).__name__}") from exc
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = response.text[:200]
            raise CRMError(f"{response.status_code}: {detail}")
        return response.json()

    @staticmethod
    def _student(raw: dict) -> Student:
        sub = raw.get("current_subscription")
        subscription = None
        if sub:
            subscription = SubscriptionInfo(
                type_id=str(sub["type_id"]),
                name=sub["type_name"],
                sessions_total=sub.get("sessions_total"),
                sessions_remaining=sub.get("sessions_remaining"),
                valid_from=_date(sub.get("valid_from")),
                valid_until=_date(sub.get("valid_until")),
                status=STATUS.get(sub.get("status"), sub.get("status") or "unknown"),
                price=Decimal(str(sub["price"])) if sub.get("price") is not None else None,
            )
        parent = raw.get("parent") or {}
        group = raw.get("group") or {}
        return Student(
            id=str(raw["id"]),
            name=raw["full_name"],
            first_name=_first_name(raw["full_name"]),
            group_id=str(group["id"]) if group.get("id") is not None else None,
            group_name=group.get("name"),
            contact=Contact(parent.get("full_name", ""), parent.get("email") or None, parent.get("phone") or None),
            joined_on=_date(raw.get("joined_on")),
            subscription=subscription,
            has_prepaid_next=bool(raw.get("has_prepaid_next")),
            visits=tuple(sorted(_date(d) for d in raw.get("visit_dates", []))),
            debt=Decimal(str(raw.get("debt_rub") or "0")),
            is_frozen=bool(raw.get("is_frozen")),
        )

    async def list_students(self) -> list[Student]:
        if self._cache and _time.monotonic() - self._cache[0] < CACHE_SECONDS:
            return self._cache[1]
        students = [self._student(r) for r in await self._request("GET", "/students", params={"history_days": 70})]
        self._cache = (_time.monotonic(), students)
        return students

    async def get_student(self, student_id: str) -> Optional[Student]:
        return next((s for s in await self.list_students() if s.id == str(student_id)), None)

    async def price_list(self) -> list[PriceItem]:
        return [
            PriceItem(id=str(p["id"]), name=p["name"], price=Decimal(str(p["price"])),
                      sessions=p.get("sessions_count"), valid_days=p.get("valid_days"),
                      category=p.get("category") or "group")
            for p in await self._request("GET", "/price-list")
        ]

    async def list_groups(self) -> list[Group]:
        return [
            Group(id=str(g["id"]), name=g["name"], student_ids=tuple(str(s) for s in g["student_ids"]))
            for g in await self._request("GET", "/groups")
        ]

    async def apply_renewal(self, student_id: str, price_item_id: str, amount: Decimal, payment_id: str) -> str:
        data = await self._request("POST", "/renewals", json={
            "child_id": int(student_id), "subscription_type_id": int(price_item_id),
            "amount": str(amount), "payment_id": payment_id,
        })
        self._cache = None
        return f"subscription:{data['subscription_id']}"

    async def record_payment(self, student_id: str, description: str, amount: Decimal, payment_id: str) -> str:
        data = await self._request("POST", "/payments", json={
            "child_id": int(student_id), "description": description[:200],
            "amount": str(amount), "payment_id": payment_id,
        })
        return f"payment:{data['record_id']}"

    async def notify_parent(self, student_id: str, title: str, text: str, url: Optional[str]) -> bool:
        try:
            await self._request("POST", "/notifications", json={
                "child_id": int(student_id), "title": title[:120], "text": text[:1000], "url": url,
            })
        except CRMError as exc:
            if str(exc).startswith("409"):
                return False
            raise
        return True

    async def aclose(self) -> None:
        await self._client.aclose()
