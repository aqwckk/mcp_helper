from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.crm.demo import DemoCRM
from app.payments.mcp_client import MCPOutcomeUnknown, YooKassaMCP
from app.payments.receipt import FiscalProfile
from app.policy import Limits, Policy
from app.store import Store

TODAY = date(2026, 12, 6)


def twice_a_week(weeks: int, offset: int = 0) -> list[int]:
    return [offset + w * 7 + d for w in range(weeks) for d in (1, 4)]


SCHOOL = {
    "price_list": [
        {"id": "8", "name": "Абонемент 8 занятий", "price": 4800, "sessions": 8, "valid_days": 30},
        {"id": "4", "name": "Абонемент 4 занятия", "price": 2800, "sessions": 4, "valid_days": 30},
    ],
    "groups": [{"id": "g1", "name": "Мини 5-7 лет"}, {"id": "g2", "name": "Старшая"}],
    "students": [
        {
            "id": "1", "name": "Аня Healthy", "group_id": "g1", "joined_days_ago": 200,
            "contact": {"parent_name": "Мама Ани", "email": "anya@example.test"},
            "subscription": {"type_id": "8", "name": "Абонемент 8 занятий", "sessions_total": 8,
                             "sessions_remaining": 5, "valid_from_days_ago": 10, "valid_until_days_ago": -20},
            "visits_days_ago": twice_a_week(10),
        },
        {
            "id": "2", "name": "Боря Fading", "group_id": "g1", "joined_days_ago": 200,
            "contact": {"parent_name": "Папа Бори", "phone": "+7 (901) 000-00-02"},
            "subscription": {"type_id": "8", "name": "Абонемент 8 занятий", "sessions_total": 8,
                             "sessions_remaining": 6, "valid_from_days_ago": 25, "valid_until_days_ago": -5},
            "visits_days_ago": [20] + twice_a_week(7, offset=22),
        },
        {
            "id": "3", "name": "Вера Expired", "group_id": "g2", "joined_days_ago": 300,
            "contact": {"parent_name": "Мама Веры", "email": "vera@example.test"},
            "subscription": {"type_id": "8", "name": "Абонемент 8 занятий", "sessions_total": 8,
                             "sessions_remaining": 0, "valid_from_days_ago": 45, "valid_until_days_ago": 12,
                             "status": "expired"},
            "visits_days_ago": twice_a_week(9, offset=13),
        },
        {
            "id": "4", "name": "Гоша Frozen", "group_id": "g2", "joined_days_ago": 300,
            "contact": {"parent_name": "Мама Гоши", "email": "gosha@example.test"},
            "is_frozen": True,
            "visits_days_ago": twice_a_week(6, offset=25),
        },
        {
            "id": "5", "name": "Даша NoContact", "group_id": "g1", "joined_days_ago": 100,
            "contact": {"parent_name": "Без контактов"},
            "visits_days_ago": twice_a_week(10),
        },
    ],
}


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.payments: dict[str, dict] = {}
        self.fail_create_with: Exception | None = None

    async def list_tools(self) -> list[dict]:
        return []

    async def call(self, tool: str, arguments: dict):
        self.calls.append((tool, arguments))
        if tool in ("create_payment", "create_invoice"):
            if self.fail_create_with:
                raise self.fail_create_with
            pid = f"p{len(self.payments) + 1}"
            # Формы ответов повторяют живой MCP-сервер хакатона
            obj = {"id": pid, "status": "pending", "amount": arguments["amount"],
                   "description": arguments.get("description"),
                   "confirmation_url": f"https://pay.test/{pid}"}
            if tool == "create_invoice":
                obj = {"id": pid, "status": "pending", "amount": arguments["amount"],
                       "description": arguments.get("description"), "url": f"https://pay.test/{pid}",
                       "expires_at": arguments["expires_at"]}
            self.payments[pid] = obj
            return obj
        if tool == "get_payment":
            return self.payments[arguments["id"]]
        if tool == "get_invoice":
            return self.payments[arguments["id"]]
        if tool == "get_receipts":
            return {"items": [{"id": "r1", "type": "payment", "status": "succeeded"}]}
        raise AssertionError(f"unexpected tool {tool}")


@pytest.fixture
def crm() -> DemoCRM:
    return DemoCRM(SCHOOL, today=TODAY)


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def store() -> Store:
    return Store(":memory:")


@pytest.fixture
def policy(store, crm, transport) -> Policy:
    return Policy(
        store=store,
        crm=crm,
        mcp=YooKassaMCP(transport, timeout=5),
        profile=FiscalProfile(tax_system_code=2, vat_code=1),
        limits=Limits(discount_cap_percent=10, max_single_amount=Decimal("30000"),
                      max_daily_amount=Decimal("300000")),
        school_timezone="Asia/Yekaterinburg",
    )


__all__ = ["MCPOutcomeUnknown", "TODAY"]
