"""Детерминированный расчет риска ухода.

Код находит факты и считает балл, модель только объясняет найденное владельцу.
Так результат воспроизводим, проверяем тестами и не зависит от настроения LLM.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

from app.crm.base import Student

HIGH = 50
RECENT_PURCHASE_DAYS = 14
MEDIUM = 30


@dataclass(frozen=True)
class Signal:
    code: str
    weight: int
    facts: dict


@dataclass(frozen=True)
class RiskAssessment:
    student_id: str
    score: int
    level: str  # high, medium, low, none
    signals: tuple[Signal, ...] = field(default_factory=tuple)
    blockers: tuple[str, ...] = field(default_factory=tuple)

    @property
    def at_risk(self) -> bool:
        return self.level in ("high", "medium")


def _visits_between(visits: tuple[date, ...], start: date, end: date) -> int:
    return sum(1 for v in visits if start <= v <= end)


def renewal_blockers(student: Student, today: date) -> list[str]:
    """Почему продление сейчас не предлагается. Риск при этом может оставаться: купил и не ходит."""
    blockers: list[str] = []
    if student.is_frozen:
        blockers.append("subscription_frozen")
    if student.has_prepaid_next:
        blockers.append("next_subscription_prepaid")
    sub = student.subscription
    if sub and sub.status == "active" and sub.valid_from and 0 <= (today - sub.valid_from).days < RECENT_PURCHASE_DAYS:
        blockers.append("recently_renewed")
    return blockers


def assess(student: Student, today: date) -> RiskAssessment:
    blockers: list[str] = []
    if student.is_frozen:
        blockers.append("subscription_frozen")
    if student.has_prepaid_next:
        blockers.append("next_subscription_prepaid")
    if blockers:
        return RiskAssessment(student.id, 0, "none", (), tuple(blockers))

    signals: list[Signal] = []
    visits = tuple(sorted(student.visits))
    last_visit: Optional[date] = visits[-1] if visits else None
    sub = student.subscription

    # Абонемент закончился, нового нет
    if sub and sub.valid_until and sub.valid_until < today:
        days_ago = (today - sub.valid_until).days
        if days_ago <= 45:
            signals.append(Signal("expired_not_renewed", 50, {"expired_days_ago": days_ago}))
    elif sub and sub.status == "used_up":
        signals.append(Signal("expired_not_renewed", 50, {"sessions_remaining": 0}))

    # Абонемент вот-вот закончится
    if sub and sub.status == "active":
        remaining = sub.sessions_remaining
        days_left = (sub.valid_until - today).days if sub.valid_until else None
        if (remaining is not None and remaining <= 1) or (days_left is not None and 0 <= days_left <= 5):
            signals.append(
                Signal("ending_soon", 35, {"sessions_remaining": remaining, "days_until_expiry": days_left})
            )

    # Посещаемость падает относительно собственной нормы ученика
    baseline_start, baseline_end = today - timedelta(days=70), today - timedelta(days=22)
    baseline_weeks = 7.0
    if student.joined_on and student.joined_on > baseline_start:
        baseline_weeks = max((baseline_end - student.joined_on).days / 7, 0)
    baseline_visits = _visits_between(visits, baseline_start, baseline_end)
    recent_visits = _visits_between(visits, today - timedelta(days=21), today)
    if baseline_weeks >= 2:
        per_week = baseline_visits / baseline_weeks
        if per_week >= 1.2 and recent_visits <= 1:
            signals.append(
                Signal(
                    "attendance_drop",
                    35,
                    {"usual_visits_per_week": round(per_week, 1), "visits_last_3_weeks": recent_visits},
                )
            )

    # Совсем перестал ходить
    if last_visit is not None:
        days_since = (today - last_visit).days
        if days_since >= 21:
            signals.append(Signal("no_visits", 40, {"days_since_last_visit": days_since}))

    # Новичок, который отваливается после первых недель
    if student.joined_on and 21 <= (today - student.joined_on).days <= 60:
        first_two_weeks = _visits_between(visits, student.joined_on, student.joined_on + timedelta(days=14))
        last_two_weeks = _visits_between(visits, today - timedelta(days=14), today)
        if first_two_weeks >= 3 and last_two_weeks <= 1:
            signals.append(
                Signal(
                    "new_student_dropping",
                    35,
                    {"visits_first_2_weeks": first_two_weeks, "visits_last_2_weeks": last_two_weeks},
                )
            )

    if student.debt > 0:
        signals.append(Signal("debt", 25, {"debt_rub": str(student.debt)}))

    score = min(sum(s.weight for s in signals), 100)
    level = "high" if score >= HIGH else "medium" if score >= MEDIUM else "low" if score > 0 else "none"
    return RiskAssessment(student.id, score, level, tuple(signals), ())


def rank(students: list[Student], today: date) -> list[RiskAssessment]:
    assessments = [assess(s, today) for s in students]
    return sorted((a for a in assessments if a.at_risk), key=lambda a: a.score, reverse=True)
