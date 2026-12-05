"""Настройки приложения. Все секреты читаются только из окружения или файла .env."""
from __future__ import annotations

from decimal import Decimal
from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # LLM: любой OpenAI-совместимый провайдер (Cloud.ru Foundation Models, vLLM, Ollama)
    llm_provider: str = "openai_compatible"
    llm_base_url: str = "https://foundation-models.api.cloud.ru/v1"
    llm_model: str = "Qwen/Qwen3.6-35B-A3B"
    llm_api_key: SecretStr = SecretStr("")
    llm_timeout_seconds: float = 60.0
    llm_max_steps: int = 8
    llm_max_tokens: int = 2000
    # Qwen3 и похожие модели: режим рассуждений тратит лимит токенов и замедляет вызовы инструментов
    llm_thinking: bool = False

    # MCP ЮKassa
    yookassa_mcp_url: str = "https://mcp.yookassa.ru/hackathon"
    yookassa_mcp_token: SecretStr = SecretStr("")
    mcp_timeout_seconds: float = 30.0

    # CRM
    crm_adapter: str = "demo"
    demo_data_path: str = "data/demo_school.json"
    siyanie_api_url: str = "http://127.0.0.1:8001"
    siyanie_agent_key: SecretStr = SecretStr("")
    crm_timeout_seconds: float = 20.0

    # Профиль школы для чеков (54-ФЗ). Значения по умолчанию: УСН доходы, без НДС, услуга, полная предоплата.
    school_name: str = "Сияние"
    school_timezone: str = "Asia/Yekaterinburg"
    receipt_tax_system_code: int = Field(default=2, ge=1, le=6)
    receipt_vat_code: int = Field(default=1, ge=1, le=12)
    receipt_payment_subject: str = "service"
    receipt_payment_mode: str = "full_prepayment"

    # Ограничения, которые задает владелец. Агент не может их превысить.
    owner_discount_cap_percent: int = Field(default=10, ge=0, le=50)
    max_single_amount_rub: Decimal = Decimal("30000")
    max_daily_amount_rub: Decimal = Decimal("300000")
    agent_enabled: bool = True

    # Хранилище агента
    database_path: str = "data/agent.sqlite3"

    # Публичное демо: ограничение запросов к LLM с одного IP
    demo_llm_requests_per_hour: int = 30
    demo_approvals_per_hour: int = 30
    # Ключ, с которым CRM ходит в API агента (заголовок X-Agent-UI-Key). Пусто: API открыт (локальная разработка)
    ui_key: SecretStr = SecretStr("")

    # Фоновые задачи
    scheduler_enabled: bool = True
    watch_interval_seconds: float = 120.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
