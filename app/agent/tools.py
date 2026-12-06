"""Инструменты, доступные модели.

Правила набора:
- инструменты чтения отдают факты без персональных данных: ученики только по ссылкам C-17;
- денежные инструменты создают черновик, а не платеж. Подтвердить черновик модель не может,
  такого инструмента нет. Суммы, получателей и чек считает слой Policy;
- ошибки возвращаются модели как {"error", "hint"}, чтобы она исправила вызов.
"""
from __future__ import annotations

import inspect
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Optional

from app.agent.llm import tidy
from app.agent.refs import from_ref, to_ref
from app.crm.base import CRMAdapter, CRMError, Student
from app.payments.mcp_client import MCPToolError, YooKassaMCP
from app.payments.receipt import ReceiptError
from app.policy import Policy, PolicyError
from app.risk.signals import RiskAssessment, assess, rank, renewal_blockers
from app.store import Store

MAX_PROPOSALS_PER_RUN = 15
PROPOSAL_TOOLS = frozenset({"propose_renewal", "propose_collection"})


class ToolError(ValueError):
    """Ошибка в аргументах. Текст адресован модели."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


SIGNAL_TEXT: dict[str, Callable[[dict], str]] = {
    "expired_not_renewed": lambda f: (
        f"абонемент закончился {f['expired_days_ago']} дн. назад, новый не куплен"
        if "expired_days_ago" in f
        else "занятия в абонементе закончились, новый не куплен"
    ),
    "ending_soon": lambda f: "абонемент заканчивается: "
    + ", ".join(
        part
        for part in (
            f"осталось занятий {f['sessions_remaining']}" if f.get("sessions_remaining") is not None else "",
            f"дней до конца {f['days_until_expiry']}" if f.get("days_until_expiry") is not None else "",
        )
        if part
    ),
    "attendance_drop": lambda f: (
        f"обычно ходил {f['usual_visits_per_week']} раз в неделю, за последние 3 недели {f['visits_last_3_weeks']}"
    ),
    "no_visits": lambda f: f"не был на занятиях {f['days_since_last_visit']} дн.",
    "new_student_dropping": lambda f: (
        f"новичок: за первые 2 недели {f['visits_first_2_weeks']} посещений, за последние 2 недели "
        f"{f['visits_last_2_weeks']}"
    ),
    "debt": lambda f: f"долг {f['debt_rub']} руб.",
}

BLOCKER_TEXT = {
    "subscription_frozen": "абонемент заморожен, ученик не уходит",
    "next_subscription_prepaid": "следующий абонемент уже оплачен",
    "recently_renewed": "абонемент куплен меньше двух недель назад, продление предлагать рано",
}


def _stem(word: str) -> str:
    """Основа слова без падежного окончания: «осиповой» -> «осипов»."""
    word = word.replace("ё", "е")
    return word[: max(3, len(word) - 2)] if len(word) > 4 else word


def _risk(assessment: RiskAssessment) -> dict:
    return {
        "level": assessment.level,
        "score": assessment.score,
        "signals": [SIGNAL_TEXT.get(s.code, lambda f: s.code)(s.facts) for s in assessment.signals],
        "not_a_risk_because": [BLOCKER_TEXT.get(b, b) for b in assessment.blockers],
    }


def _student_facts(student: Student, today: date) -> dict:
    sub = student.subscription
    visits = sorted(student.visits)
    subscription = None
    if sub:
        subscription = {
            "price_item_id": sub.type_id,
            "name": sub.name,
            "status": sub.status,
            "sessions_total": sub.sessions_total,
            "sessions_remaining": sub.sessions_remaining,
            "valid_until": sub.valid_until.isoformat() if sub.valid_until else None,
            "days_until_expiry": (sub.valid_until - today).days if sub.valid_until else None,
        }
    return {
        "student_ref": to_ref(student.id),
        "group_id": student.group_id,
        "group": student.group_name,
        "days_in_school": (today - student.joined_on).days if student.joined_on else None,
        "subscription": subscription,
        "is_frozen": student.is_frozen,
        "has_prepaid_next": student.has_prepaid_next,
        "visits_last_3_weeks": sum(1 for v in visits if v >= today - timedelta(days=21)),
        "visits_last_10_weeks": sum(1 for v in visits if v >= today - timedelta(days=70)),
        "days_since_last_visit": (today - visits[-1]).days if visits else None,
        "debt_rub": str(student.debt),
        "parent_contact_available": bool(student.contact.email or student.contact.phone),
    }


# ---------------------------------------------------------------- аргументы
def _str(args: dict, key: str, *, required: bool = True, max_len: int = 1000) -> Optional[str]:
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ToolError(f"Не передан параметр {key}.")
        return None
    if not isinstance(value, (str, int)):
        raise ToolError(f"Параметр {key} должен быть строкой.")
    value = str(value).strip()
    if len(value) > max_len:
        raise ToolError(f"Параметр {key} длиннее {max_len} символов, сократи.")
    return value


def _int(args: dict, key: str, default: Optional[int] = None, *, lo: int, hi: int) -> int:
    value = args.get(key, default)
    if value is None:
        raise ToolError(f"Не передан параметр {key}.")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"Параметр {key} должен быть целым числом.") from None
    if number != value and not (isinstance(value, str) and value.strip() == str(number)):
        if not (isinstance(value, float) and value.is_integer()):
            raise ToolError(f"Параметр {key} должен быть целым числом.")
    if not lo <= number <= hi:
        raise ToolError(f"Параметр {key} должен быть от {lo} до {hi}.")
    return number


def _student_id(args: dict, key: str = "student_ref") -> str:
    ref = _str(args, key, max_len=40)
    student_id = from_ref(ref)
    if student_id is None:
        raise ToolError(f"{key} должен иметь вид C-17.", "Бери ссылку из list_at_risk или list_groups.")
    return student_id


def _parent_message(args: dict, student: Student) -> str:
    text = _str(args, "message", max_len=700)
    lowered = text.lower()
    if "http" in lowered or "www." in lowered or "://" in lowered:
        raise ToolError("В тексте родителю не должно быть ссылок.", "Ссылку на оплату код добавит сам.")
    return tidy(text.replace("{имя}", student.call_name))


# ------------------------------------------------------------------ набор
@dataclass
class Toolbox:
    crm: CRMAdapter
    policy: Policy
    store: Store
    mcp: Optional[YooKassaMCP]
    proposals_made: int = 0
    created_drafts: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._handlers: dict[str, Callable[[dict], Awaitable[Any]]] = {
            "list_at_risk": self.list_at_risk,
            "find_student": self.find_student,
            "get_student": self.get_student,
            "get_price_list": self.get_price_list,
            "list_groups": self.list_groups,
            "list_drafts": self.list_drafts,
            "list_payments": self.list_payments,
            "check_payment": self.check_payment,
            "finance_summary": self.finance_summary,
            "propose_renewal": self.propose_renewal,
            "propose_collection": self.propose_collection,
        }

    @property
    def names(self) -> list[str]:
        return list(self._handlers)

    @property
    def proposals_left(self) -> int:
        return max(MAX_PROPOSALS_PER_RUN - self.proposals_made, 0)

    async def call(self, name: str, args: dict) -> dict:
        handler = self._handlers.get(name)
        if handler is None:
            return {"error": f"Инструмента {name} нет.", "hint": f"Доступны: {', '.join(self._handlers)}."}
        try:
            result = handler(args)
            if inspect.isawaitable(result):
                result = await result
            return result
        except ToolError as exc:
            return {"error": str(exc), "hint": exc.hint or "Исправь аргументы и повтори."}
        except (PolicyError, ReceiptError) as exc:
            return {"error": str(exc), "hint": "Это правило школы. Не обходи его, выбери другой вариант или сообщи владельцу."}
        except MCPToolError as exc:
            return {"error": exc.message, "hint": exc.hint}
        except CRMError as exc:
            return {"error": f"CRM недоступна: {exc}", "hint": "Не повторяй сейчас, сообщи владельцу."}

    # ------------------------------------------------------------- чтение
    async def list_at_risk(self, args: dict) -> dict:
        limit = _int(args, "limit", 10, lo=1, hi=30)
        today = self.crm.today()
        students = {s.id: s for s in await self.crm.list_students()}
        ranked = rank(list(students.values()), today)
        active = {d["subject_ref"]: d for d in self.store.list_drafts(("proposed", "approved", "executing"))}
        items = []
        for assessment in ranked[:limit]:
            student = students[assessment.student_id]
            facts = _student_facts(student, today)
            items.append(
                {
                    "student_ref": facts["student_ref"],
                    "group": facts["group"],
                    "subscription": facts["subscription"],
                    "risk": _risk(assessment),
                    "parent_contact_available": facts["parent_contact_available"],
                    "active_draft_id": active.get(student.id, {}).get("id"),
                    "renewal_not_needed": [BLOCKER_TEXT.get(b, b) for b in renewal_blockers(student, today)],
                }
            )
        return {"today": today.isoformat(), "total_students": len(students), "at_risk_total": len(ranked),
                "items": items}

    async def find_student(self, args: dict) -> dict:
        query = _str(args, "query", max_len=100)
        words = [_stem(w) for w in re.findall(r"[a-zа-яё]+", query.lower()) if len(w) >= 3]
        if not words:
            raise ToolError("Нужна фамилия или имя ученика.", "Передай слова владельца как есть, например «осиповой».")
        today = self.crm.today()
        found = []
        for student in await self.crm.list_students():
            name_words = [w.replace("ё", "е") for w in student.name.lower().split()]
            hits = sum(1 for q in words if any(n.startswith(q) for n in name_words))
            if hits:
                found.append((hits, student))
        if not found:
            return {"matches": [], "note": "Никого не нашел. Уточни у владельца фамилию."}
        best = max(h for h, _ in found)
        matches = [s for h, s in found if h == best][:5]
        return {
            "matches": [
                {"student_ref": to_ref(s.id), "group": s.group_name, "risk_level": assess(s, today).level}
                for s in matches
            ],
            "note": "Если учеников несколько, уточни у владельца группу." if len(matches) > 1 else "",
        }

    async def get_student(self, args: dict) -> dict:
        student = await self.crm.get_student(_student_id(args))
        if student is None:
            raise ToolError("Ученик не найден.", "Бери ссылку из list_at_risk или list_groups.")
        today = self.crm.today()
        facts = _student_facts(student, today)
        facts["risk"] = _risk(assess(student, today))
        facts["drafts"] = [
            {"id": d["id"], "status": d["status"], "title": d["title"], "total": str(d["total_amount"])}
            for d in self.store.list_drafts(limit=50)
            if d["subject_ref"] == student.id
        ][:5]
        return facts

    async def get_price_list(self, args: dict) -> dict:
        items = await self.crm.price_list()
        return {
            "discount_cap_percent": self.policy.limits.discount_cap_percent,
            "items": [
                {"price_item_id": i.id, "name": i.name, "price_rub": str(i.price), "sessions": i.sessions,
                 "valid_days": i.valid_days, "category": i.category}
                for i in items
            ],
        }

    async def list_groups(self, args: dict) -> dict:
        groups = await self.crm.list_groups()
        return {
            "items": [
                {"group_id": g.id, "name": g.name, "students": len(g.student_ids),
                 "student_refs": [to_ref(s) for s in g.student_ids]}
                for g in groups
            ]
        }

    async def list_drafts(self, args: dict) -> dict:
        status = _str(args, "status", required=False, max_len=20)
        allowed = ("proposed", "approved", "executing", "done", "failed", "rejected")
        if status and status not in allowed:
            raise ToolError(f"status может быть: {', '.join(allowed)}.")
        drafts = self.store.list_drafts((status,) if status else None, limit=30)
        return {
            "items": [
                {"draft_id": d["id"], "kind": d["kind"], "status": d["status"], "title": d["title"],
                 "student_ref": to_ref(d["subject_ref"]) if d["kind"] == "renewal" else None,
                 "total_rub": str(d["total_amount"]), "created_at": d["created_at"]}
                for d in drafts
            ]
        }

    async def list_payments(self, args: dict) -> dict:
        open_only = bool(args.get("open_only", False))
        operations = self.store.list_operations(open_only=open_only)[:50]
        return {
            "items": [
                {"operation_id": o["id"], "kind": o["kind"], "draft_id": o["draft_id"],
                 "student_ref": to_ref(o["subject_ref"]), "amount_rub": str(o["amount"]), "status": o["status"],
                 "applied_in_crm": bool(o["crm_applied"]), "receipt": o["receipt_status"],
                 "created_at": o["created_at"]}
                for o in operations
            ]
        }

    async def check_payment(self, args: dict) -> dict:
        operation_id = _str(args, "operation_id", max_len=64)
        operation = next((o for o in self.store.list_operations() if o["id"] == operation_id), None)
        if operation is None:
            raise ToolError("Операция не найдена среди операций агента.", "Бери operation_id из list_payments.")
        result = await self.policy.check_operation(operation)
        result["student_ref"] = to_ref(operation["subject_ref"])
        return result

    async def finance_summary(self, args: dict) -> dict:
        if self.mcp is None:
            raise ToolError("MCP ЮKassa не подключен.", "Сообщи владельцу.")
        days = _int(args, "days", 30, lo=1, hi=90)
        since = datetime.now(timezone.utc) - timedelta(days=days)
        totals: dict[str, dict] = {}
        cursor = None
        scanned = 0
        for _ in range(5):
            filters = {"created_at_gte": since.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "limit": 100}
            if cursor:
                filters["cursor"] = cursor
            page = await self.mcp.get_payments(**filters)
            for payment in page.get("items", []):
                scanned += 1
                status = payment.get("status", "unknown")
                bucket = totals.setdefault(status, {"count": 0, "sum_rub": Decimal("0")})
                bucket["count"] += 1
                try:
                    bucket["sum_rub"] += Decimal(str((payment.get("amount") or {}).get("value", "0")))
                except InvalidOperation:
                    pass
            cursor = page.get("next_cursor")
            if not cursor:
                break
        agent_ops = self.store.list_operations()
        return {
            "period_days": days,
            "source": "ЮKassa, все платежи магазина",
            "payments_scanned": scanned,
            "truncated": bool(cursor),
            "by_status": {k: {"count": v["count"], "sum_rub": str(v["sum_rub"])} for k, v in totals.items()},
            "agent_operations": {
                "total": len(agent_ops),
                "paid": sum(1 for o in agent_ops if o["status"] == "succeeded"),
                "waiting": sum(1 for o in agent_ops if o["status"] == "pending"),
            },
        }

    # ------------------------------------------------------- предложения
    def _count_proposal(self) -> None:
        if self.proposals_made >= MAX_PROPOSALS_PER_RUN:
            raise ToolError(
                f"За один запуск можно предложить не больше {MAX_PROPOSALS_PER_RUN} черновиков.",
                "Остановись и перечисли владельцу остальных учеников текстом.",
            )

    async def propose_renewal(self, args: dict) -> dict:
        self._count_proposal()
        student_id = _student_id(args)
        student = await self.crm.get_student(student_id)
        if student is None:
            raise ToolError("Ученик не найден.", "Бери ссылку из list_at_risk.")
        blockers = renewal_blockers(student, self.crm.today())
        if blockers:
            raise ToolError(
                "Продление этому ученику сейчас не предлагается: " + "; ".join(BLOCKER_TEXT.get(b, b) for b in blockers) + ".",
                "Не предлагай продление этому ученику, переходи к следующему.",
            )
        draft = await self.policy.propose_renewal(
            student_id=student_id,
            price_item_id=_str(args, "price_item_id", max_len=40),
            discount_percent=_int(args, "discount_percent", 0, lo=0, hi=100),
            reason=_str(args, "reason", max_len=500),
            message=_parent_message(args, student),
        )
        self.proposals_made += 1
        self.created_drafts.append(draft["id"])
        return {"draft_id": draft["id"], "status": draft["status"], "title": draft["title"],
                "amount_rub": str(draft["total_amount"]), "note": "Черновик ждет решения владельца.",
                "proposals_left": self.proposals_left}

    async def propose_collection(self, args: dict) -> dict:
        self._count_proposal()
        try:
            amount = Decimal(str(args.get("amount_per_student")))
        except (InvalidOperation, ValueError):
            raise ToolError("amount_per_student должен быть числом в рублях.") from None
        if amount <= 0 or amount != amount.quantize(Decimal("0.01")):
            raise ToolError("amount_per_student должен быть положительным, не больше двух знаков после точки.")
        try:
            due = date.fromisoformat(_str(args, "due_date", max_len=10))
        except ValueError:
            raise ToolError("due_date должен быть датой YYYY-MM-DD.") from None
        exclude = tuple(
            sid for sid in (from_ref(str(r)) for r in (args.get("exclude_student_refs") or [])) if sid
        )
        draft = await self.policy.propose_collection(
            group_id=_str(args, "group_id", max_len=40),
            amount_per_student=amount,
            purpose=_str(args, "purpose", max_len=100),
            due_date=due,
            reason=_str(args, "reason", max_len=500),
            message=tidy(_str(args, "message", max_len=700)),
            exclude_student_ids=exclude,
        )
        self.proposals_made += 1
        self.created_drafts.append(draft["id"])
        lines = draft["payload"]["lines"]
        return {"draft_id": draft["id"], "status": draft["status"], "title": draft["title"],
                "families": len(lines), "total_rub": str(draft["total_amount"]),
                "skipped_without_contacts": draft["payload"].get("skipped_without_contacts", 0),
                "note": "Черновик ждет решения владельца.", "proposals_left": self.proposals_left}


def _fn(name: str, description: str, properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(required)},
        },
    }


REF = {"type": "string", "description": "Ссылка на ученика вида C-17."}

TOOL_SPECS: list[dict] = [
    _fn("list_at_risk", "Ученики с риском ухода, отсортированы по баллу. Сигналы и баллы считает код.",
        {"limit": {"type": "integer", "description": "Сколько вернуть, 1..30. По умолчанию 10."}}),
    _fn("find_student", "Найти ученика по фамилии или имени в любом падеже, как написал владелец. Возвращает student_ref.",
        {"query": {"type": "string", "description": "Слова владельца, например «осиповой» или «Ева Осипова»."}}, ("query",)),
    _fn("get_student", "Факты об ученике: абонемент, посещения, долг, риск, черновики агента.",
        {"student_ref": REF}, ("student_ref",)),
    _fn("get_price_list", "Прайс школы и лимит скидки владельца.", {}),
    _fn("list_groups", "Группы школы и ссылки на учеников в них.", {}),
    _fn("list_drafts", "Черновики агента и их статусы.",
        {"status": {"type": "string", "enum": ["proposed", "approved", "executing", "done", "failed", "rejected"]}}),
    _fn("list_payments", "Платежи и счета, созданные агентом, и их статусы.",
        {"open_only": {"type": "boolean", "description": "Только неоплаченные или не учтенные в CRM."}}),
    _fn("check_payment", "Проверить в ЮKassa оплату операции агента. Если оплачено и сумма совпала, код учтет оплату в CRM.",
        {"operation_id": {"type": "string", "description": "operation_id из list_payments."}}, ("operation_id",)),
    _fn("finance_summary", "Сводка платежей магазина в ЮKassa за период: количество и суммы по статусам.",
        {"days": {"type": "integer", "description": "Период в днях, 1..90. По умолчанию 30."}}),
    _fn(
        "propose_renewal",
        "Предложить владельцу продление абонемента ученику. Создает черновик, а не платеж. "
        "Сумму считает код по прайсу, ты выбираешь тариф и скидку в пределах лимита.",
        {
            "student_ref": REF,
            "price_item_id": {"type": "string", "description": "price_item_id из get_price_list. Обычно текущий тариф ученика."},
            "discount_percent": {"type": "integer", "description": "Скидка в процентах, целое, не выше лимита владельца."},
            "reason": {"type": "string", "description": "Для владельца: 1-2 предложения с фактами, почему предлагаешь."},
            "message": {"type": "string", "description": "Текст родителю, 2-4 предложения, на Вы, без ссылок и без имени ребенка."},
        },
        ("student_ref", "price_item_id", "discount_percent", "reason", "message"),
    ),
    _fn(
        "propose_collection",
        "Предложить владельцу сбор с группы (костюмы, выступление). Создает черновик счетов каждой семье.",
        {
            "group_id": {"type": "string", "description": "group_id из list_groups."},
            "amount_per_student": {"type": "number", "description": "Сумма с одного ученика в рублях, как назвал владелец."},
            "purpose": {"type": "string", "description": "Назначение, 3..100 символов. Попадет в чек."},
            "due_date": {"type": "string", "description": "Срок оплаты YYYY-MM-DD."},
            "reason": {"type": "string", "description": "Для владельца: чье поручение и зачем."},
            "message": {"type": "string", "description": "Текст родителям, 2-4 предложения, на Вы, без ссылок."},
            "exclude_student_refs": {"type": "array", "items": {"type": "string"}, "description": "Кого не включать."},
        },
        ("group_id", "amount_per_student", "purpose", "due_date", "reason", "message"),
    ),
]
