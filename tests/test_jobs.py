"""Планировщик: напоминание через 48 часов, вариант дешевле, учет оплаты."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.jobs import Jobs


def run(coro):
    return asyncio.run(coro)


def make_jobs(policy, store):
    rt = SimpleNamespace(store=store, policy=policy, mcp=policy.mcp, crm=policy.crm)
    return Jobs(rt)


def approve_renewal(policy):
    draft = run(policy.propose_renewal(student_id="2", price_item_id="8", discount_percent=0,
                                       reason="пропуски", message="Здравствуйте!"))
    run(policy.approve_and_execute(draft["id"]))
    return policy.store.list_operations()[0]


def test_reminder_once_after_48_hours(policy, store, crm):
    approve_renewal(policy)
    jobs = make_jobs(policy, store)
    soon = datetime.now(timezone.utc) + timedelta(hours=1)
    assert run(jobs.watch_payments_once(soon))["reminders"] == 0
    later = datetime.now(timezone.utc) + timedelta(hours=49)
    assert run(jobs.watch_payments_once(later))["reminders"] == 1
    assert run(jobs.watch_payments_once(later))["reminders"] == 0
    assert crm.notifications[-1]["title"].startswith("Напоминание")
    assert crm.notifications[-1]["url"] == crm.notifications[0]["url"]


def test_no_reminders_when_agent_stopped(policy, store, crm):
    approve_renewal(policy)
    policy.enabled = False
    later = datetime.now(timezone.utc) + timedelta(hours=49)
    assert run(make_jobs(policy, store).watch_payments_once(later))["reminders"] == 0


def test_canceled_payment_leads_to_cheaper_offer_for_owner(policy, store, transport):
    op = approve_renewal(policy)
    transport.payments[op["id"]]["status"] = "canceled"
    later = datetime.now(timezone.utc) + timedelta(hours=49)
    summary = run(make_jobs(policy, store).watch_payments_once(later))
    assert summary["alternatives"] == 1
    proposed = store.list_drafts(("proposed",))
    assert len(proposed) == 1 and proposed[0]["payload"]["price_item_id"] == "4"  # 2800 вместо 4800
    assert [c[0] for c in transport.calls].count("create_payment") == 1  # новый платеж только после владельца


def test_paid_operation_applied_in_crm_by_watcher(policy, store, transport, crm):
    op = approve_renewal(policy)
    transport.payments[op["id"]]["status"] = "succeeded"
    summary = run(make_jobs(policy, store).watch_payments_once())
    assert summary["applied"] == 1 and len(crm.renewals) == 1


def test_owner_edit_recomputes_amount(policy, store):
    draft = run(policy.propose_renewal(student_id="2", price_item_id="8", discount_percent=0,
                                       reason="r", message="Здравствуйте!"))
    edited = run(policy.update_renewal(draft["id"], discount_percent=10, message="Здравствуйте! Скидка 10%."))
    assert str(edited["total_amount"]) == "4320.00"
    assert edited["payload"]["lines"][0]["amount"] == "4320.00"
