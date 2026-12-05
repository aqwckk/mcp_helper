"""API экрана владельца.

Демо открыто без входа (требование хакатона), поэтому:
- запросы к модели ограничены по IP и выполняются по одному;
- подтверждения тоже ограничены по IP; деньги идут только в тестовый магазин;
- контакты родителей на экран не отдаются.
"""
from __future__ import annotations

import time
from collections import defaultdict, deque
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.payments.mcp_client import MCPToolError
from app.policy import PolicyError
from app.risk.signals import rank

router = APIRouter(prefix="/api")


class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[tuple[str, str], deque] = defaultdict(deque)

    def check(self, key: str, bucket: str, limit: int, window: float = 3600.0) -> None:
        now = time.monotonic()
        hits = self._hits[(key, bucket)]
        while hits and now - hits[0] > window:
            hits.popleft()
        if len(hits) >= limit:
            raise HTTPException(429, "Слишком много запросов с этого адреса. Попробуйте позже.")
        hits.append(now)


limiter = RateLimiter()


def _ip(request: Request) -> str:
    # За nginx настоящий адрес приходит в X-Real-IP; nginx перезаписывает этот заголовок
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


def _rt(request: Request):
    return request.app.state.runtime


def _jobs(request: Request):
    return request.app.state.jobs


async def _names(rt) -> dict:
    return {s.id: s for s in await rt.crm.list_students()}


def _draft_view(draft: dict, students: dict, operations: list[dict]) -> dict:
    payload = draft["payload"]
    student = students.get(draft["subject_ref"]) if draft["kind"] == "renewal" else None
    return {
        "id": draft["id"],
        "kind": draft["kind"],
        "status": draft["status"],
        "title": draft["title"],
        "student": student.name if student else None,
        "group": student.group_name if student else None,
        "reason": draft["reason"],
        "message": draft["message"],
        "total": str(draft["total_amount"]),
        "base_price": payload.get("base_price"),
        "discount_percent": payload.get("discount_percent"),
        "families": len(payload.get("lines", [])),
        "due_date": payload.get("due_date"),
        "created_at": draft["created_at"],
        "error": draft.get("error"),
        "operations": [o["id"] for o in operations if o["draft_id"] == draft["id"]],
    }


def _operation_view(operation: dict, students: dict) -> dict:
    student = students.get(operation["subject_ref"])
    return {
        "id": operation["id"],
        "kind": operation["kind"],
        "draft_id": operation["draft_id"],
        "student": student.name if student else operation["subject_ref"],
        "amount": operation["amount"],
        "status": operation["status"],
        "crm_applied": bool(operation["crm_applied"]),
        "receipt": operation["receipt_status"],
        "reminded": bool(operation.get("reminded_at")),
        "followup_draft_id": operation.get("followup_draft_id") if operation.get("followup_draft_id") != "-" else None,
        "url": operation["confirmation_url"],
        "created_at": operation["created_at"],
    }


@router.get("/state")
async def state(request: Request) -> dict:
    rt = _rt(request)
    students = await _names(rt)
    at_risk = rank(list(students.values()), rt.crm.today())
    drafts = rt.store.list_drafts(limit=60)
    operations = rt.store.list_operations()
    paid = [o for o in operations if o["status"] == "succeeded"]
    return {
        "school": rt.settings.school_name,
        "today": rt.crm.today().isoformat(),
        "agent_enabled": rt.policy.enabled,
        "mcp_connected": rt.mcp is not None,
        "limits": {
            "discount_cap_percent": rt.policy.limits.discount_cap_percent,
            "max_single": str(rt.policy.limits.max_single_amount),
            "max_daily": str(rt.policy.limits.max_daily_amount),
        },
        "metrics": {
            "students": len(students),
            "at_risk": len(at_risk),
            "high_risk": sum(1 for a in at_risk if a.level == "high"),
            "proposed": sum(1 for d in drafts if d["status"] == "proposed"),
            "links_sent": len(operations),
            "paid": len(paid),
            "paid_sum": str(sum((Decimal(o["amount"]) for o in paid), Decimal("0"))),
            "applied": sum(1 for o in operations if o["crm_applied"]),
        },
        "last_scan": rt.store.get_state("last_scan"),
        "last_reconcile": rt.store.get_state("last_reconcile"),
        "drafts": [_draft_view(d, students, operations) for d in drafts],
        "operations": [_operation_view(o, students) for o in reversed(operations)][:60],
    }


@router.get("/audit")
async def audit(request: Request, limit: int = 80) -> list[dict]:
    return _rt(request).store.recent_audit(min(max(limit, 1), 300))


def _policy_call_error(exc: Exception) -> HTTPException:
    if isinstance(exc, MCPToolError):
        return HTTPException(502, f"ЮKassa: {exc.message}. {exc.hint}")
    return HTTPException(409, str(exc))


@router.post("/drafts/{draft_id}/approve")
async def approve(draft_id: str, request: Request) -> dict:
    limiter.check(_ip(request), "approve", request.app.state.settings.demo_approvals_per_hour)
    rt = _rt(request)
    try:
        draft = await rt.policy.approve_and_execute(draft_id, actor="owner")
    except (PolicyError, MCPToolError) as exc:
        raise _policy_call_error(exc)
    return {"status": draft["status"], "error": draft.get("error")}


@router.post("/drafts/{draft_id}/reject")
async def reject(draft_id: str, request: Request) -> dict:
    if not _rt(request).policy.reject(draft_id, actor="owner"):
        raise HTTPException(409, "Черновик уже обработан.")
    return {"status": "rejected"}


class DraftEdit(BaseModel):
    discount_percent: int = Field(ge=0, le=100)
    message: str = Field(min_length=1, max_length=1000)


@router.post("/drafts/{draft_id}/edit")
async def edit(draft_id: str, body: DraftEdit, request: Request) -> dict:
    try:
        draft = await _rt(request).policy.update_renewal(
            draft_id, discount_percent=body.discount_percent, message=body.message
        )
    except PolicyError as exc:
        raise _policy_call_error(exc)
    return {"total": str(draft["total_amount"])}


@router.post("/operations/{operation_id}/check")
async def check(operation_id: str, request: Request) -> dict:
    rt = _rt(request)
    operation = rt.store.get_operation(operation_id)
    if operation is None:
        raise HTTPException(404, "Операция не найдена.")
    try:
        return await rt.policy.check_operation(operation)
    except (PolicyError, MCPToolError) as exc:
        raise _policy_call_error(exc)


class ChatMessage(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=4000)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    history: list[ChatMessage] = Field(default_factory=list, max_length=12)


@router.post("/chat")
async def chat(body: ChatRequest, request: Request) -> dict:
    limiter.check(_ip(request), "llm", request.app.state.settings.demo_llm_requests_per_hour)
    jobs = _jobs(request)
    if jobs.agent_lock.locked():
        raise HTTPException(429, "Агент сейчас занят другим запросом. Повторите через несколько секунд.")
    history = [m.model_dump() for m in body.history[-6:]]
    async with jobs.agent_lock:
        result = await _rt(request).agent.run(body.message, history=history)
    return {
        "answer": result.rendered,
        "raw": result.text,
        "drafts": result.drafts,
        "steps": [{"tool": s.tool, "ok": "error" not in s.result, "seconds": s.seconds} for s in result.steps],
        "error": result.error,
    }


@router.post("/scan")
async def scan(request: Request) -> dict:
    limiter.check(_ip(request), "llm", request.app.state.settings.demo_llm_requests_per_hour)
    jobs = _jobs(request)
    if jobs.agent_lock.locked():
        raise HTTPException(429, "Агент сейчас занят. Повторите через несколько секунд.")
    result = await jobs.morning_scan(actor="owner")
    return {"answer": result.rendered, "drafts": result.drafts, "error": result.error,
            "steps": [{"tool": s.tool, "ok": "error" not in s.result, "seconds": s.seconds} for s in result.steps]}


@router.post("/watch")
async def watch(request: Request) -> dict:
    limiter.check(_ip(request), "watch", 60)
    return await _jobs(request).watch_payments_once()


@router.post("/reconcile")
async def reconcile(request: Request) -> dict:
    limiter.check(_ip(request), "reconcile", 10)
    return await _jobs(request).reconcile()


class Toggle(BaseModel):
    enabled: bool


@router.post("/agent")
async def toggle(body: Toggle, request: Request) -> dict:
    rt = _rt(request)
    rt.policy.enabled = body.enabled
    rt.store.set_state("agent_enabled", body.enabled)
    rt.store.audit("owner", "agent_enabled" if body.enabled else "agent_stopped", {})
    return {"agent_enabled": rt.policy.enabled}
