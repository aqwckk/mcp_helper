"""Единый интерфейс CRM. Чтобы подключить другую школу, достаточно реализовать CRMAdapter."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional, Protocol


@dataclass(frozen=True)
class Contact:
    parent_name: str
    email: Optional[str] = None
    phone: Optional[str] = None


@dataclass(frozen=True)
class SubscriptionInfo:
    type_id: str
    name: str
    sessions_total: Optional[int]
    sessions_remaining: Optional[int]
    valid_from: Optional[date]
    valid_until: Optional[date]
    status: str  # active, expired, frozen, used_up
    price: Optional[Decimal] = None


@dataclass(frozen=True)
class Student:
    id: str
    name: str
    group_id: Optional[str]
    group_name: Optional[str]
    contact: Contact
    joined_on: Optional[date] = None
    subscription: Optional[SubscriptionInfo] = None
    has_prepaid_next: bool = False
    visits: tuple[date, ...] = field(default_factory=tuple)
    debt: Decimal = Decimal("0")
    is_frozen: bool = False
    first_name: str = ""  # для обращения в тексте родителю; пусто, если CRM не знает

    @property
    def call_name(self) -> str:
        return self.first_name or (self.name.split()[0] if self.name else "")


@dataclass(frozen=True)
class PriceItem:
    id: str
    name: str
    price: Decimal
    sessions: Optional[int]
    valid_days: Optional[int]
    category: str = "group"


@dataclass(frozen=True)
class Group:
    id: str
    name: str
    student_ids: tuple[str, ...]


class CRMError(RuntimeError):
    """CRM недоступна или отклонила запрос."""


class CRMAdapter(Protocol):
    name: str

    def today(self) -> date: ...

    async def list_students(self) -> list[Student]: ...

    async def get_student(self, student_id: str) -> Optional[Student]: ...

    async def price_list(self) -> list[PriceItem]: ...

    async def list_groups(self) -> list[Group]: ...

    async def apply_renewal(
        self, student_id: str, price_item_id: str, amount: Decimal, payment_id: str
    ) -> str:
        """Оформить оплаченный абонемент. Вызывается только после проверки оплаты в ЮKassa."""
        ...

    async def record_payment(
        self, student_id: str, description: str, amount: Decimal, payment_id: str
    ) -> str:
        """Учесть оплату сбора или счета. Вызывается только после проверки оплаты в ЮKassa."""
        ...

    async def notify_parent(self, student_id: str, title: str, text: str, url: Optional[str]) -> bool:
        """Отправить родителю сообщение (в кабинет, на почту). True, если доставлено в CRM."""
        ...
