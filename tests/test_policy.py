"""Проверки слоя безопасности: что агент не может сделать даже при ошибке модели."""
import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest

from app.payments.mcp_client import MCPOutcomeUnknown
from app.policy import PolicyError, apply_discount
from tests.conftest import TODAY


def run(coro):
    return asyncio.run(coro)


def renewal(policy, **overrides):
    args = dict(student_id="2", price_item_id="8", discount_percent=0, reason="пропуски", message="Привет")
    args.update(overrides)
    return run(policy.propose_renewal(**args))


def test_amount_comes_from_price_list_not_from_model(policy):
    draft = renewal(policy, discount_percent=10)
    assert draft["total_amount"] == apply_discount(Decimal("4800"), 10) == Decimal("4320.00")
    assert draft["status"] == "proposed"


def test_discount_above_owner_cap_rejected(policy):
    with pytest.raises(PolicyError, match="лимита"):
        renewal(policy, discount_percent=11)


def test_unknown_student_or_tariff_rejected(policy):
    with pytest.raises(PolicyError, match="не найден"):
        renewal(policy, student_id="999")
    with pytest.raises(PolicyError, match="не найден"):
        renewal(policy, price_item_id="999")


def test_student_without_contact_rejected(policy):
    with pytest.raises(PolicyError, match="email или телефона"):
        renewal(policy, student_id="5")


def test_second_active_draft_for_same_student_rejected(policy):
    renewal(policy)
    with pytest.raises(PolicyError, match="Уже есть активный черновик"):
        renewal(policy)


def test_nothing_is_sent_before_owner_approval(policy, transport):
    renewal(policy)
    assert transport.calls == []


def test_approve_creates_payment_with_receipt_and_notifies(policy, transport, crm):
    draft = renewal(policy)
    result = run(policy.approve_and_execute(draft["id"]))
    assert result["status"] == "done"
    tool, args = transport.calls[0]
    assert tool == "create_payment"
    assert args["amount"] == {"value": "4800.00", "currency": "RUB"}
    assert args["receipt"]["customer"] == {"phone": "79010000002"}
    assert set(args) == {"amount", "description", "receipt", "save_payment_method"}
    assert args["description"].endswith(f"#{draft['id']}")
    assert crm.notifications[0]["url"].startswith("https://pay.test/")


def test_double_approve_executes_once(policy, transport):
    draft = renewal(policy)
    run(policy.approve_and_execute(draft["id"]))
    with pytest.raises(PolicyError):
        run(policy.approve_and_execute(draft["id"]))
    assert [c[0] for c in transport.calls] == ["create_payment"]


def test_rejected_draft_cannot_be_executed(policy, transport):
    draft = renewal(policy)
    assert policy.reject(draft["id"])
    with pytest.raises(PolicyError):
        run(policy.approve_and_execute(draft["id"]))
    assert transport.calls == []


def test_timeout_on_create_is_not_retried(policy, transport):
    transport.fail_create_with = TimeoutError()
    draft = renewal(policy)
    result = run(policy.approve_and_execute(draft["id"]))
    assert result["status"] == "failed"
    assert "повторять не буду" in result["error"]
    assert len(transport.calls) == 1


def test_crm_updated_only_after_yookassa_confirms_payment(policy, transport, crm, store):
    draft = renewal(policy)
    run(policy.approve_and_execute(draft["id"]))
    op = store.list_operations()[0]

    run(policy.check_operation(op))
    assert crm.renewals == []

    transport.payments[op["id"]]["status"] = "succeeded"
    result = run(policy.check_operation(store.list_operations()[0]))
    assert result["applied"] is True
    assert result["receipt"] == "succeeded"
    assert crm.renewals[0]["payment_id"] == op["id"]

    run(policy.check_operation(store.list_operations()[0]))
    assert len(crm.renewals) == 1


def test_amount_mismatch_blocks_crm_update(policy, transport, crm, store):
    draft = renewal(policy)
    run(policy.approve_and_execute(draft["id"]))
    op = store.list_operations()[0]
    transport.payments[op["id"]].update(status="succeeded", amount={"value": "1.00", "currency": "RUB"})
    result = run(policy.check_operation(op))
    assert result["status"] == "amount_mismatch"
    assert crm.renewals == []


def test_collection_creates_invoice_per_family(policy, transport, crm):
    draft = run(
        policy.propose_collection(
            group_id="g1", amount_per_student=Decimal("3000"), purpose="Костюмы к отчетному концерту",
            due_date=TODAY + timedelta(days=14), reason="поручение владельца", message="Сбор на костюмы",
        )
    )
    assert draft["payload"]["skipped_without_contacts"] == 1
    assert draft["total_amount"] == Decimal("6000.00")
    run(policy.approve_and_execute(draft["id"]))
    assert [c[0] for c in transport.calls] == ["create_invoice", "create_invoice"]


def test_single_and_daily_limits(policy, store):
    policy.limits = policy.limits.__class__(10, Decimal("1000"), Decimal("300000"))
    with pytest.raises(PolicyError, match="лимита одной операции"):
        renewal(policy)


def test_stopped_agent_cannot_execute(policy, transport):
    draft = renewal(policy)
    policy.enabled = False
    with pytest.raises(PolicyError, match="остановлен"):
        run(policy.approve_and_execute(draft["id"]))
    assert transport.calls == []


def test_outcome_unknown_is_specific_type():
    assert issubclass(MCPOutcomeUnknown, RuntimeError)
