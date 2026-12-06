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

import asyncio
import hmac

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.payments.mcp_client import MCPToolError
from app.policy import PolicyError
from app.agent.tools import SIGNAL_TEXT
from app.risk.signals import rank, renewal_blockers



def require_ui_key(request: Request) -> None:
    expected = request.app.state.settings.ui_key.get_secret_value()
    if not expected:
        return
    given = request.headers.get("x-agent-ui-key", "")
    if not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "Нет доступа")


router = APIRouter(prefix="/api", dependencies=[Depends(require_ui_key)])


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


def _operation_view(operation: dict, students: dict, drafts_by_id: Optional[dict] = None) -> dict:
    student = students.get(operation["subject_ref"])
    draft = (drafts_by_id or {}).get(operation["draft_id"])
    return {
        "id": operation["id"],
        "kind": operation["kind"],
        "draft_id": operation["draft_id"],
        "title": draft["title"] if draft else None,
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


def _risk_view(assessment, student, drafts: list[dict], operations: list[dict], today) -> dict:
    """Ученик в зоне риска и что по нему уже сделано."""
    own_ops = [o for o in operations if o["subject_ref"] == student.id]
    own_drafts = [d for d in drafts if d["kind"] == "renewal" and d["subject_ref"] == student.id]
    has_contact = bool(student.contact and (student.contact.phone or student.contact.email))
    if any(o["status"] == "succeeded" for o in own_ops):
        action = "paid"
    elif any(o["status"] in ("pending", "waiting_for_capture") for o in own_ops):
        action = "sent"
    elif any(d["status"] == "proposed" for d in own_drafts):
        action = "proposed"
    elif "recently_renewed" in renewal_blockers(student, today):
        action = "recent"
    elif not has_contact:
        action = "no_contact"
    else:
        action = "none"
    return {
        "student_id": student.id,
        "student": student.name,
        "group": student.group_name,
        "level": assessment.level,
        "score": assessment.score,
        "signals": [SIGNAL_TEXT.get(s.code, lambda f, c=s.code: c)(s.facts) for s in assessment.signals],
        "action": action,
    }


@router.get("/state")
async def state(request: Request) -> dict:
    rt = _rt(request)
    students = await _names(rt)
    at_risk = rank(list(students.values()), rt.crm.today())
    all_drafts = rt.store.list_drafts(limit=500)
    drafts = all_drafts[:60]
    drafts_by_id = {d["id"]: d for d in all_drafts}
    operations = rt.store.list_operations()
    paid = [o for o in operations if o["status"] == "succeeded"]
    return {
        "school": rt.settings.school_name,
        "today": rt.crm.today().isoformat(),
        "agent_enabled": rt.policy.enabled,
        "connected": bool(rt.store.get_state("connected", False)),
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
        "operations": [_operation_view(o, students, drafts_by_id) for o in reversed(operations)][:60],
        "at_risk": [_risk_view(a, students[a.student_id], all_drafts, operations, rt.crm.today()) for a in at_risk if a.student_id in students],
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
    if body.enabled and not rt.store.get_state("connected", False):
        raise HTTPException(409, "Сначала подключите помощника.")
    rt.policy.enabled = body.enabled
    rt.store.set_state("agent_enabled", body.enabled)
    rt.store.audit("owner", "agent_enabled" if body.enabled else "agent_stopped", {})
    return {"agent_enabled": rt.policy.enabled}


TAX_SYSTEMS = {1: "ОСН", 2: "УСН доходы", 3: "УСН доходы минус расходы", 4: "ЕНВД", 5: "ЕСХН", 6: "Патент"}
REQUIRED_TOOLS = {"create_payment", "create_invoice", "get_payment", "get_invoice", "get_payments", "get_receipts"}


@router.get("/status")
async def status(request: Request) -> dict:
    rt = _rt(request)
    return {
        "connected": bool(rt.store.get_state("connected", False)),
        "agent_enabled": rt.policy.enabled,
        "connected_at": rt.store.get_state("connected_at"),
        "school": rt.settings.school_name,
    }


@router.post("/connect")
async def connect(request: Request) -> dict:
    """Подключение из CRM: проверить доступы и включить помощника."""
    limiter.check(_ip(request), "connect", 20)
    rt = _rt(request)
    checks = []

    try:
        students = await rt.crm.list_students()
        groups = await rt.crm.list_groups()
        prices = await rt.crm.price_list()
        checks.append({"name": "Данные CRM", "ok": True,
                       "detail": f"учеников {len(students)}, групп {len(groups)}, тарифов {len(prices)}"})
    except Exception as exc:
        checks.append({"name": "Данные CRM", "ok": False, "detail": f"нет доступа: {str(exc)[:120]}"})

    if rt.mcp is None:
        checks.append({"name": "ЮKassa", "ok": False, "detail": "не задан токен MCP"})
    else:
        try:
            tools = {t["name"] for t in await rt.mcp.list_tools()}
            missing = REQUIRED_TOOLS - tools
            checks.append({"name": "ЮKassa", "ok": not missing,
                           "detail": "платежи, счета и чеки доступны" if not missing
                           else f"нет инструментов: {', '.join(sorted(missing))}"})
        except Exception as exc:
            checks.append({"name": "ЮKassa", "ok": False, "detail": f"нет подключения: {str(exc)[:120]}"})

    profile = rt.policy.profile
    checks.append({"name": "Чеки 54-ФЗ", "ok": True,
                   "detail": f"{TAX_SYSTEMS.get(profile.tax_system_code, profile.tax_system_code)}, "
                             f"{'без НДС' if profile.vat_code == 1 else f'НДС код {profile.vat_code}'}, услуга"})
    checks.append({"name": "Правила", "ok": True,
                   "detail": f"скидка до {rt.policy.limits.discount_cap_percent}%, "
                             f"одна операция до {rt.policy.limits.max_single_amount:.0f} руб., "
                             "каждая ссылка только после вашего подтверждения"})

    ok = all(c["ok"] for c in checks)
    if ok:
        first_time = not rt.store.get_state("connected", False)
        rt.store.set_state("connected", True)
        rt.store.set_state("agent_enabled", True)
        rt.store.set_state("connected_at", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        rt.policy.enabled = rt.settings.agent_enabled
        rt.store.audit("owner", "connected", {})
        jobs = _jobs(request)
        rt.store.set_state("scan_date", rt.crm.today().isoformat())  # чтобы расписание не повторило обход сегодня
        if first_time and not jobs.agent_lock.locked():
            # первый обход сразу, чтобы владелец увидел предложения
            asyncio.create_task(jobs.morning_scan(actor="owner"))
    return {"ok": ok, "checks": checks}


@router.post("/disconnect")
async def disconnect(request: Request) -> dict:
    rt = _rt(request)
    rt.store.set_state("connected", False)
    rt.policy.enabled = False
    rt.store.audit("owner", "disconnected", {})
    return {"connected": False}
