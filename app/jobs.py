"""Фоновые задачи агента.

- проверка оплат каждые 2 минуты: статус в ЮKassa, учет в CRM после подтверждения;
- через 48 часов без оплаты: одно напоминание родителю (pending) или
  вариант дешевле владельцу (платеж отменен);
- утренний обход в 09:00 по времени школы;
- ночная сверка в 03:00: платежи ЮKassa против операций агента.
Каждая задача ловит свои ошибки и пишет их в журнал: сбой одной не останавливает остальные.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Optional

from app.payments import operations as ops

if TYPE_CHECKING:
    from app.runtime import Runtime

log = logging.getLogger("jobs")
REMIND_AFTER = timedelta(hours=48)
MORNING = time(9, 0)
NIGHT = time(3, 0)


def _age(operation: dict, now: datetime) -> timedelta:
    return now - datetime.fromisoformat(operation["created_at"])


class Jobs:
    def __init__(self, runtime: "Runtime", *, watch_interval: float = 120.0) -> None:
        self.rt = runtime
        self.watch_interval = watch_interval
        self.agent_lock = asyncio.Lock()  # один запуск модели за раз: обход, чат
        self._tasks: list[asyncio.Task] = []

    # --------------------------------------------------------- проверки оплат
    async def watch_payments_once(self, now: Optional[datetime] = None) -> dict:
        now = now or datetime.now(timezone.utc)
        summary = {"checked": 0, "applied": 0, "reminders": 0, "alternatives": 0, "errors": 0}
        if self.rt.mcp is None:
            return summary
        for operation in self.rt.store.operations_to_watch():
            try:
                if operation["status"] != "canceled":
                    result = await self.rt.policy.check_operation(operation)
                    summary["checked"] += 1
                    summary["applied"] += int(bool(result.get("applied")) and not operation["crm_applied"])
                    operation = self.rt.store.get_operation(operation["id"])
                if _age(operation, now) < REMIND_AFTER:
                    continue
                if not self.rt.policy.enabled:
                    continue  # агент остановлен: оплаты учитываем, но родителям ничего не шлем
                if operation["status"] == "pending" and not operation.get("reminded_at"):
                    await self.rt.policy.send_reminder(operation)
                    summary["reminders"] += 1
                elif operation["status"] == "canceled":
                    if await self.rt.policy.propose_alternative(operation):
                        summary["alternatives"] += 1
            except Exception as exc:  # одна операция не должна останавливать остальные
                summary["errors"] += 1
                self.rt.store.audit("system", "watch_error", {"operation_id": operation["id"], "error": str(exc)[:300]})
        if any(summary[k] for k in ("applied", "reminders", "alternatives", "errors")):
            self.rt.store.audit("system", "watch_summary", summary)
        return summary

    # -------------------------------------------------------------- сверка
    async def reconcile(self, days: int = 3) -> dict:
        """Сверить платежи ЮKassa за период с операциями агента."""
        if self.rt.mcp is None:
            return {}
        since = datetime.now(timezone.utc) - timedelta(days=days)
        known = {o["id"]: o for o in self.rt.store.list_operations()}
        seen, cursor, mismatched, orphans, unapplied = 0, None, [], [], []
        for _ in range(10):
            filters = {"created_at_gte": since.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "limit": 100}
            if cursor:
                filters["cursor"] = cursor
            page = await self.rt.mcp.get_payments(**filters)
            for payment in page.get("items", []):
                seen += 1
                operation = known.get(payment["id"])
                draft_id = ops.draft_id_from_description(payment.get("description"))
                if operation is None:
                    if draft_id and self.rt.store.get_draft(draft_id):
                        # создан агентом, но ответ на create не дошел (исход был неизвестен)
                        orphans.append({"payment_id": payment["id"], "draft_id": draft_id, "status": payment.get("status")})
                    continue
                if operation["status"] != payment.get("status"):
                    mismatched.append(payment["id"])
                    await self.rt.policy.check_operation(operation)
                elif payment.get("status") == "succeeded" and not operation["crm_applied"]:
                    unapplied.append(payment["id"])
                    await self.rt.policy.check_operation(operation)
            cursor = page.get("next_cursor")
            if not cursor:
                break
        report = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "payments_seen": seen,
            "agent_operations": len(known),
            "status_fixed": len(mismatched),
            "applied_late": len(unapplied),
            "orphans": orphans,
        }
        self.rt.store.set_state("last_reconcile", report)
        self.rt.store.audit("system", "reconcile", report)
        return report

    # --------------------------------------------------------- расписание
    def _school_now(self) -> datetime:
        return datetime.now(self.rt.policy.tz)

    async def morning_scan(self, actor: str = "scheduler"):
        async with self.agent_lock:
            result = await self.rt.agent.morning_scan()
        self.rt.store.set_state("last_scan", {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "by": actor,
            "drafts": result.drafts,
            "text": result.rendered,
            "error": result.error,
        })
        return result

    async def _due_daily(self, key: str, at: time, job) -> None:
        now = self._school_now()
        today = now.date().isoformat()
        if now.time() >= at and self.rt.store.get_state(key) != today:
            self.rt.store.set_state(key, today)
            await job()

    async def _loop(self, name: str, interval: float, fn) -> None:
        while True:
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("job %s failed", name)
                self.rt.store.audit("system", "job_error", {"job": name, "error": str(exc)[:300]})
            await asyncio.sleep(interval)

    async def _tick_daily(self) -> None:
        if not self.rt.policy.enabled:
            return
        await self._due_daily("scan_date", MORNING, self.morning_scan)
        await self._due_daily("reconcile_date", NIGHT, self.reconcile)

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._loop("watch", self.watch_interval, self.watch_payments_once)),
            asyncio.create_task(self._loop("daily", 60, self._tick_daily)),
        ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
