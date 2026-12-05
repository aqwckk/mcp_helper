import asyncio

from app.risk.signals import assess, rank
from tests.conftest import TODAY


def _students(crm):
    return {s.id: s for s in asyncio.run(crm.list_students())}


def test_healthy_student_not_flagged(crm):
    result = assess(_students(crm)["1"], TODAY)
    assert result.level == "none"
    assert not result.at_risk


def test_attendance_drop_detected(crm):
    result = assess(_students(crm)["2"], TODAY)
    codes = {s.code for s in result.signals}
    assert "attendance_drop" in codes
    assert result.at_risk


def test_expired_subscription_detected(crm):
    result = assess(_students(crm)["3"], TODAY)
    assert "expired_not_renewed" in {s.code for s in result.signals}
    assert result.level == "high"


def test_frozen_subscription_is_not_a_risk(crm):
    result = assess(_students(crm)["4"], TODAY)
    assert result.level == "none"
    assert result.blockers == ("subscription_frozen",)


def test_rank_orders_by_score(crm):
    ranked = rank(list(_students(crm).values()), TODAY)
    # У ученика 2 два сигнала (абонемент кончается и пропуски), поэтому он выше
    assert [a.student_id for a in ranked] == ["2", "3"]
    assert ranked[0].score == 70
