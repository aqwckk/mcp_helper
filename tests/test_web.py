"""API для CRM: доступ по ключу, подключение, запрет денежных действий до подключения."""
import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.agent.tools import Toolbox
from app.jobs import Jobs
from app.web.api import router

KEY = "k" * 40


class FakeAgent:
    async def morning_scan(self):
        return SimpleNamespace(drafts=[], rendered="", error=None, steps=[])


def make_client(policy, store, crm, key=KEY):
    app = FastAPI()
    app.include_router(router)
    settings = SimpleNamespace(ui_key=SecretStr(key), school_name="Тест", agent_enabled=True,
                               demo_llm_requests_per_hour=100, demo_approvals_per_hour=100)
    rt = SimpleNamespace(settings=settings, store=store, policy=policy, crm=crm, mcp=policy.mcp,
                         agent=FakeAgent(), toolbox=Toolbox(crm=crm, policy=policy, store=store, mcp=policy.mcp))
    app.state.settings, app.state.runtime, app.state.jobs = settings, rt, Jobs(rt)
    policy.enabled = False
    return TestClient(app)


def test_key_required(policy, store, crm):
    client = make_client(policy, store, crm)
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers={"X-Agent-UI-Key": "wrong"}).status_code == 401
    assert client.get("/api/status", headers={"X-Agent-UI-Key": KEY}).json()["connected"] is False


def test_cannot_approve_before_connect(policy, store, crm, transport):
    client = make_client(policy, store, crm)
    draft = asyncio.run(policy.propose_renewal(student_id="2", price_item_id="8", discount_percent=0,
                                               reason="r", message="Здравствуйте!"))
    response = client.post(f"/api/drafts/{draft['id']}/approve", headers={"X-Agent-UI-Key": KEY})
    assert response.status_code == 409
    assert transport.calls == []


def test_connect_runs_checks_and_enables(policy, store, crm, monkeypatch):
    client = make_client(policy, store, crm)

    async def tools():
        return [{"name": n} for n in ("create_payment", "create_invoice", "get_payment", "get_invoice",
                                      "get_payments", "get_receipts")]

    monkeypatch.setattr(policy.mcp, "list_tools", tools)
    result = client.post("/api/connect", headers={"X-Agent-UI-Key": KEY}).json()
    assert result["ok"] is True
    assert [c["name"] for c in result["checks"]] == ["Данные CRM", "ЮKassa", "Чеки 54-ФЗ", "Правила"]
    assert policy.enabled is True and store.get_state("connected") is True


def test_state_lists_at_risk_with_action(policy, store, crm):
    client = make_client(policy, store, crm)
    asyncio.run(policy.propose_renewal(student_id="2", price_item_id="8", discount_percent=0,
                                       reason="r", message="Здравствуйте!"))
    data = client.get("/api/state", headers={"X-Agent-UI-Key": KEY}).json()
    risk = {r["student_id"]: r for r in data["at_risk"]}
    assert risk["2"]["action"] == "proposed" and risk["2"]["signals"]
    assert risk["3"]["action"] == "none"
    assert data["operations"] == []
