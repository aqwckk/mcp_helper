"""Слой безопасности: через него проходит каждое денежное действие агента.

Модель предлагает, код проверяет, владелец подтверждает, код выполняет.
- Модель передает только ссылки на объекты CRM (ученик, тариф, группа) и текст.
- Суммы считает код: цена из прайса школы, скидка не выше лимита владельца.
- Получатели и контакты берутся из CRM в момент выполнения, модель их не видит.
- Черновик выполняется один раз: статус меняется атомарно, повторный запуск
  пропускает уже созданные операции.
- Оплату подтверждает только ответ ЮKassa: статус succeeded, совпадение суммы
  и принадлежность операции черновику проверяет код.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from app.crm.base import CRMAdapter, Student
from app.payments.mcp_client import MCPOutcomeUnknown, MCPToolError, YooKassaMCP
from app.payments.receipt import FiscalProfile, ReceiptError, ReceiptLine, build_receipt, money
from app.payments import operations as ops
from app.store import DuplicateDraft, Store


class PolicyError(ValueError):
    """Действие запрещено правилами. Текст ошибки адресован модели и владельцу."""


@dataclass(frozen=True)
class Limits:
    discount_cap_percent: int
    max_single_amount: Decimal
    max_daily_amount: Decimal


def apply_discount(price: Decimal, percent: int) -> Decimal:
    """Цена со скидкой, округленная до рубля в пользу клиента."""
    discounted = Decimal(price) * (Decimal(100 - percent) / Decimal(100))
    return discounted.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(Decimal("0.01"))


class Policy:
    def __init__(
        self,
        *,
        store: Store,
        crm: CRMAdapter,
        mcp: Optional[YooKassaMCP],
        profile: FiscalProfile,
        limits: Limits,
        school_timezone: str,
        enabled: bool = True,
    ) -> None:
        self.store = store
        self.crm = crm
        self.mcp = mcp
        self.profile = profile
        self.limits = limits
        self.tz = ZoneInfo(school_timezone)
        self.enabled = enabled

    # ------------------------------------------------------------ черновики
    async def propose_renewal(
        self,
        *,
        student_id: str,
        price_item_id: str,
        discount_percent: int,
        reason: str,
        message: str,
    ) -> dict:
        if not 0 <= discount_percent <= self.limits.discount_cap_percent:
            raise PolicyError(
                f"Скидка {discount_percent}% вне лимита владельца: допустимо от 0 до "
                f"{self.limits.discount_cap_percent}%."
            )
        student = await self._student(student_id)
        item = await self._price_item(price_item_id)
        amount = apply_discount(item.price, discount_percent)
        self._check_single(amount)
        self._check_contact(student)

        title = f"Продление: {item.name}"
        lines = [
            {
                "line_ref": student.id,
                "student_id": student.id,
                "description": item.name,
                "amount": str(amount),
            }
        ]
        return self._create(
            kind="renewal",
            subject_ref=student.id,
            dedupe_key=f"renewal:{student.id}",
            title=title,
            reason=reason,
            message=message,
            payload={
                "price_item_id": item.id,
                "price_item_name": item.name,
                "base_price": str(item.price),
                "discount_percent": discount_percent,
                "lines": lines,
            },
            total=amount,
        )

    async def propose_collection(
        self,
        *,
        group_id: str,
        amount_per_student: Decimal,
        purpose: str,
        due_date: date,
        reason: str,
        message: str,
        exclude_student_ids: tuple[str, ...] = (),
    ) -> dict:
        purpose = (purpose or "").strip()
        if not 3 <= len(purpose) <= 100:
            raise PolicyError("Назначение сбора должно быть от 3 до 100 символов.")
        amount = money(amount_per_student)
        self._check_single(amount)
        today = self.crm.today()
        if not today < due_date <= today + timedelta(days=60):
            raise PolicyError("Срок оплаты должен быть в будущем и не дальше 60 дней.")

        groups = {g.id: g for g in await self.crm.list_groups()}
        group = groups.get(group_id)
        if group is None:
            raise PolicyError(f"Группа {group_id} не найдена. Возьми id из list_groups.")
        students = [await self.crm.get_student(sid) for sid in group.student_ids if sid not in exclude_student_ids]
        recipients = [s for s in students if s is not None and (s.contact.email or s.contact.phone)]
        if not recipients:
            raise PolicyError("В группе нет учеников с контактами родителей.")

        lines = [
            {"line_ref": s.id, "student_id": s.id, "description": purpose, "amount": str(amount)}
            for s in recipients
        ]
        total = amount * len(lines)
        return self._create(
            kind="collection",
            subject_ref=group.id,
            dedupe_key=f"collection:{group.id}:{purpose.lower()}",
            title=f"Сбор: {purpose}, группа {group.name}",
            reason=reason,
            message=message,
            payload={
                "group_id": group.id,
                "group_name": group.name,
                "purpose": purpose,
                "due_date": due_date.isoformat(),
                "lines": lines,
                "skipped_without_contacts": len(students) - len(recipients),
            },
            total=total,
        )

    def _create(self, *, kind, subject_ref, dedupe_key, title, reason, message, payload, total) -> dict:
        try:
            draft = self.store.create_draft(
                kind=kind,
                subject_ref=subject_ref,
                dedupe_key=dedupe_key,
                title=title,
                reason=reason.strip()[:1000],
                message=message.strip()[:1000],
                payload=payload,
                total_amount=total,
            )
        except DuplicateDraft:
            existing = self.store.active_draft_for(dedupe_key)
            raise PolicyError(
                f"Уже есть активный черновик {existing['id'] if existing else ''} для этого предмета. "
                "Второй не создаю."
            )
        self.store.audit("agent", "draft_created", {"draft_id": draft["id"], "kind": kind, "total": str(total)})
        return draft

    # ----------------------------------------------------- решение владельца
    def reject(self, draft_id: str, actor: str = "owner") -> bool:
        ok = self.store.transition(draft_id, "proposed", "rejected")
        if ok:
            self.store.audit(actor, "draft_rejected", {"draft_id": draft_id})
        return ok

    async def approve_and_execute(self, draft_id: str, actor: str = "owner") -> dict:
        """Вызывается только из интерфейса владельца. У модели такого инструмента нет."""
        if not self.enabled:
            raise PolicyError("Агент остановлен владельцем.")
        if self.mcp is None:
            raise PolicyError("MCP ЮKassa не настроен.")
        if not self.store.transition(draft_id, "proposed", "approved"):
            raise PolicyError("Черновик уже обработан или не найден.")
        self.store.audit(actor, "draft_approved", {"draft_id": draft_id})
        return await self.execute(draft_id)

    async def execute(self, draft_id: str) -> dict:
        if not self.store.transition(draft_id, "approved", "executing"):
            raise PolicyError("Черновик не в статусе approved.")
        draft = self.store.get_draft(draft_id)
        errors: list[str] = []
        for line in draft["payload"]["lines"]:
            if self.store.operation_for_line(draft_id, line["line_ref"]):
                continue  # уже создано при прошлом запуске
            try:
                await self._execute_line(draft, line)
            except (PolicyError, ReceiptError, MCPToolError) as exc:
                errors.append(f"{line['line_ref']}: {exc}")
            except MCPOutcomeUnknown as exc:
                errors.append(f"{line['line_ref']}: {exc}. Проверю по списку платежей, повторять не буду.")
        if errors:
            self.store.transition(draft_id, "executing", "failed", error="; ".join(errors)[:2000])
            self.store.audit("system", "draft_failed", {"draft_id": draft_id, "errors": errors})
        else:
            self.store.transition(draft_id, "executing", "done")
            self.store.audit("system", "draft_done", {"draft_id": draft_id})
        return self.store.get_draft(draft_id)

    async def _execute_line(self, draft: dict, line: dict) -> None:
        amount = money(line["amount"])
        self._check_single(amount)
        self._check_daily(amount)
        student = await self._student(line["student_id"])
        receipt = build_receipt(
            self.profile,
            [ReceiptLine(description=line["description"], unit_price=amount)],
            email=student.contact.email,
            phone=student.contact.phone,
        )
        description = ops.payment_description(draft, line)
        if draft["kind"] == "collection":
            due = date.fromisoformat(draft["payload"]["due_date"])
            expires_at = datetime.combine(due, time(23, 59), tzinfo=self.tz).astimezone(timezone.utc)
            result = await self.mcp.create_invoice(
                ops.invoice_args(amount, description, receipt, expires_at)
            )
            kind = "invoice"
        else:
            result = await self.mcp.create_payment(
                ops.payment_args(amount, description, receipt)
            )
            kind = "payment"

        operation_id = result.get("id")
        if not operation_id:
            raise MCPToolError(f"create_{kind}", "ответ без идентификатора операции")
        url = ops.confirmation_url(result)
        self.store.add_operation(
            operation_id=operation_id,
            draft_id=draft["id"],
            line_ref=line["line_ref"],
            kind=kind,
            subject_ref=student.id,
            amount=amount,
            status=result.get("status", "pending"),
            confirmation_url=url,
        )
        delivered = await self.crm.notify_parent(student.id, draft["title"], draft["message"], url)
        self.store.audit(
            "system",
            "operation_created",
            {"draft_id": draft["id"], "operation_id": operation_id, "kind": kind, "notified": delivered},
        )

    # ------------------------------------------------------ проверка оплаты
    async def check_operation(self, operation: dict) -> dict:
        """Сверить операцию с ЮKassa и, если она оплачена, учесть в CRM. Деньги не двигает."""
        if self.mcp is None:
            raise PolicyError("MCP ЮKassa не настроен.")
        if operation["kind"] == "invoice":
            invoice = await self.mcp.get_invoice(operation["id"])
            status = ops.invoice_status(invoice)
            payment_id = ops.invoice_payment_id(invoice)
            paid_amount = ops.invoice_amount(invoice)
        else:
            payment = await self.mcp.get_payment(operation["id"])
            status = payment.get("status", "unknown")
            payment_id = payment.get("id")
            paid_amount = ops.amount_of(payment)

        self.store.update_operation(operation["id"], status=status)
        if status != "succeeded" or operation["crm_applied"]:
            return {"operation_id": operation["id"], "status": status, "applied": bool(operation["crm_applied"])}

        if paid_amount is None or money(paid_amount) != money(operation["amount"]):
            self.store.update_operation(operation["id"], last_error="Сумма в ЮKassa не совпадает с черновиком")
            self.store.audit("system", "amount_mismatch", {"operation_id": operation["id"]})
            return {"operation_id": operation["id"], "status": "amount_mismatch", "applied": False}

        receipt_status = None
        if payment_id:
            receipts = await self.mcp.get_receipts(payment_id=payment_id)
            receipt_status = ops.receipt_status(receipts)
            self.store.update_operation(operation["id"], receipt_status=receipt_status)

        draft = self.store.get_draft(operation["draft_id"])
        reference = payment_id or operation["id"]
        if draft["kind"] == "renewal":
            crm_ref = await self.crm.apply_renewal(
                operation["subject_ref"], draft["payload"]["price_item_id"], money(operation["amount"]), reference
            )
        else:
            crm_ref = await self.crm.record_payment(
                operation["subject_ref"], draft["payload"]["purpose"], money(operation["amount"]), reference
            )
        self.store.update_operation(operation["id"], crm_applied=1)
        self.store.audit(
            "system",
            "crm_applied",
            {"operation_id": operation["id"], "crm_ref": crm_ref, "receipt_status": receipt_status},
        )
        return {"operation_id": operation["id"], "status": status, "applied": True, "receipt": receipt_status}

    # ------------------------------------------------- правка владельцем
    async def update_renewal(self, draft_id: str, *, discount_percent: int, message: str, actor: str = "owner") -> dict:
        """Владелец меняет скидку или текст до подтверждения. Сумму по-прежнему считает код."""
        draft = self.store.get_draft(draft_id)
        if draft is None or draft["status"] != "proposed" or draft["kind"] != "renewal":
            raise PolicyError("Менять можно только предложенное продление.")
        if not 0 <= discount_percent <= self.limits.discount_cap_percent:
            raise PolicyError(f"Скидка вне лимита: от 0 до {self.limits.discount_cap_percent}%.")
        message = (message or "").strip()
        if not 10 <= len(message) <= 1000 or "://" in message or "www." in message.lower():
            raise PolicyError("Текст родителю: от 10 до 1000 символов, без ссылок.")
        payload = dict(draft["payload"])
        item = await self._price_item(payload["price_item_id"])
        amount = apply_discount(item.price, discount_percent)
        self._check_single(amount)
        payload["discount_percent"] = discount_percent
        payload["base_price"] = str(item.price)
        payload["lines"] = [{**line, "amount": str(amount)} for line in payload["lines"]]
        if not self.store.update_proposed_draft(draft_id, payload=payload, total_amount=amount, message=message):
            raise PolicyError("Черновик уже обработан.")
        self.store.audit(actor, "draft_edited", {"draft_id": draft_id, "discount_percent": discount_percent,
                                                 "total": str(amount)})
        return self.store.get_draft(draft_id)

    # ------------------------------------------------ после выставления
    async def send_reminder(self, operation: dict) -> bool:
        """Одно напоминание родителю о неоплаченной ссылке. Текст фиксированный, ссылка та же."""
        if operation.get("reminded_at") or not operation.get("confirmation_url"):
            return False
        draft = self.store.get_draft(operation["draft_id"])
        text = (
            "Здравствуйте! Напоминаем, что ссылка на оплату еще действует. "
            "Если появились вопросы или нужен другой вариант, напишите администратору школы."
        )
        delivered = await self.crm.notify_parent(
            operation["subject_ref"], f"Напоминание: {draft['title']}"[:120], text, operation["confirmation_url"]
        )
        self.store.update_operation(operation["id"], reminded_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self.store.audit("system", "reminder_sent", {"operation_id": operation["id"], "delivered": delivered})
        return delivered

    async def propose_alternative(self, operation: dict) -> Optional[dict]:
        """Платеж за продление отменен: предложить владельцу вариант дешевле (или тот же, если дешевле нет)."""
        if operation.get("followup_draft_id") or operation["kind"] != "payment":
            return None
        draft = self.store.get_draft(operation["draft_id"])
        if draft is None or draft["kind"] != "renewal":
            self.store.update_operation(operation["id"], followup_draft_id="-")
            return None
        items = await self.crm.price_list()
        current = next((i for i in items if i.id == draft["payload"]["price_item_id"]), None)
        cheaper = sorted(
            (i for i in items if current and i.category == current.category and i.price < current.price),
            key=lambda i: i.price,
            reverse=True,
        )
        item = cheaper[0] if cheaper else current
        if item is None:
            self.store.update_operation(operation["id"], followup_draft_id="-")
            return None
        reason = (
            f"Ссылку на «{draft['payload'].get('price_item_name', draft['title'])}» не оплатили, платеж отменен. "
            + (f"Предлагаю вариант дешевле: {item.name} за {item.price} руб." if cheaper else "Дешевле тарифа нет, предлагаю повторить.")
        )
        message = (
            "Здравствуйте! Подобрали для вашего ребенка "
            + ("более доступный вариант абонемента" if cheaper else "новую ссылку на продление абонемента")
            + f": {item.name}. Оплатить можно по ссылке ниже."
        )
        try:
            new = await self.propose_renewal(
                student_id=operation["subject_ref"], price_item_id=item.id, discount_percent=0,
                reason=reason, message=message,
            )
        except PolicyError as exc:
            self.store.update_operation(operation["id"], followup_draft_id="-", last_error=str(exc)[:500])
            return None
        self.store.update_operation(operation["id"], followup_draft_id=new["id"])
        self.store.audit("system", "alternative_proposed", {"operation_id": operation["id"], "draft_id": new["id"]})
        return new

    # ------------------------------------------------------------ проверки
    async def _student(self, student_id: str) -> Student:
        student = await self.crm.get_student(student_id)
        if student is None:
            raise PolicyError("Ученик не найден. Бери ссылку только из list_at_risk или list_groups.")
        return student

    async def _price_item(self, price_item_id: str):
        items = {p.id: p for p in await self.crm.price_list()}
        item = items.get(price_item_id)
        if item is None:
            raise PolicyError(f"Тариф {price_item_id} не найден. Бери id только из get_price_list.")
        return item

    def _check_contact(self, student: Student) -> None:
        if not (student.contact.email or student.contact.phone):
            raise PolicyError("У родителя нет email или телефона для чека. Предложи владельцу связаться лично.")

    def _check_single(self, amount: Decimal) -> None:
        if amount > self.limits.max_single_amount:
            raise PolicyError(
                f"Сумма {amount} больше лимита одной операции {self.limits.max_single_amount}. Нужна ручная работа."
            )

    def _check_daily(self, amount: Decimal) -> None:
        start = datetime.combine(datetime.now(self.tz).date(), time.min, tzinfo=self.tz)
        used = self.store.amount_created_since(start.astimezone(timezone.utc).isoformat(timespec="seconds"))
        if used + amount > self.limits.max_daily_amount:
            raise PolicyError("Достигнут дневной лимит сумм, выставленных агентом. Продолжу завтра или после решения владельца.")
