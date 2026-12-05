"""Сборка зависимостей из настроек: CRM, MCP ЮKassa, слой правил, агент."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.agent.llm import build_llm
from app.agent.loop import Agent
from app.agent.tools import Toolbox
from app.config import Settings
from app.crm.base import CRMAdapter
from app.payments.mcp_client import StreamableHTTPTransport, YooKassaMCP
from app.payments.receipt import FiscalProfile
from app.policy import Limits, Policy
from app.store import Store


@dataclass
class Runtime:
    settings: Settings
    store: Store
    crm: CRMAdapter
    mcp: Optional[YooKassaMCP]
    policy: Policy
    toolbox: Toolbox
    agent: Agent


def build_crm(settings: Settings) -> CRMAdapter:
    if settings.crm_adapter == "siyanie":
        from app.crm.siyanie import SiyanieCRM

        return SiyanieCRM(settings.siyanie_api_url, settings.siyanie_agent_key.get_secret_value(),
                          settings.school_timezone, settings.crm_timeout_seconds)
    if settings.crm_adapter == "demo":
        from app.crm.demo import DemoCRM

        return DemoCRM.from_file(settings.demo_data_path)
    raise ValueError(f"Неизвестный CRM_ADAPTER: {settings.crm_adapter}")


def build_runtime(settings: Settings) -> Runtime:
    if settings.database_path != ":memory:":
        Path(settings.database_path).parent.mkdir(parents=True, exist_ok=True)
    store = Store(settings.database_path)
    crm = build_crm(settings)
    token = settings.yookassa_mcp_token.get_secret_value()
    mcp = None
    if token:
        transport = StreamableHTTPTransport(settings.yookassa_mcp_url, token, settings.mcp_timeout_seconds)
        mcp = YooKassaMCP(transport, timeout=settings.mcp_timeout_seconds, audit=store.audit)
    policy = Policy(
        store=store,
        crm=crm,
        mcp=mcp,
        profile=FiscalProfile.from_settings(settings),
        limits=Limits(settings.owner_discount_cap_percent, settings.max_single_amount_rub,
                      settings.max_daily_amount_rub),
        school_timezone=settings.school_timezone,
        enabled=settings.agent_enabled,
    )
    toolbox = Toolbox(crm=crm, policy=policy, store=store, mcp=mcp)
    agent = Agent(llm=build_llm(settings), toolbox=toolbox, store=store, school=settings.school_name,
                  max_steps=settings.llm_max_steps)
    return Runtime(settings, store, crm, mcp, policy, toolbox, agent)
