"""Клиент MCP-сервера ЮKassa.

Особенности, которые учитывает клиент:
- токен передается только в заголовке Authorization и никогда не попадает в модель;
- у MCP-сервера нет идемпотентности: при таймауте создающего запроса клиент
  не повторяет его вслепую, а сообщает, что исход неизвестен (OutcomeUnknown).
  Вызывающий код проверяет по get_payments, создалась ли операция;
- ошибки инструментов превращаются в короткие подсказки, которые модель
  может использовать, чтобы исправить запрос.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Optional, Protocol

CREATING_TOOLS = frozenset({"create_payment", "create_invoice", "create_refund"})


class MCPToolError(RuntimeError):
    """Инструмент вернул ошибку. hint объясняет модели, что поправить."""

    def __init__(self, tool: str, message: str, hint: str = "") -> None:
        super().__init__(f"{tool}: {message}")
        self.tool = tool
        self.message = message
        self.hint = hint


class MCPOutcomeUnknown(RuntimeError):
    """Создающий запрос не получил ответа. Операция могла создаться, повторять нельзя."""

    def __init__(self, tool: str, reason: str) -> None:
        super().__init__(f"{tool}: исход неизвестен ({reason})")
        self.tool = tool


class MCPTransport(Protocol):
    async def call(self, tool: str, arguments: dict) -> Any: ...

    async def list_tools(self) -> list[dict]: ...


def hint_for(message: str) -> str:
    """Перевод типовых ошибок ЮKassa в инструкцию для модели или оператора."""
    text = message.lower()
    if "receipt" in text or "чек" in text:
        return "Проблема с данными чека. Чек собирает код из профиля школы: не меняй его, проверь email или телефон родителя."
    if "amount" in text or "сумм" in text:
        return "Сумма не принята. Суммы считает код: пересоздай черновик, не подставляй сумму вручную."
    if "not found" in text or "не найден" in text:
        return "Операция не найдена. Проверь идентификатор: бери его только из результатов предыдущих инструментов."
    if "unauthorized" in text or "401" in text or "token" in text:
        return "Нет доступа к MCP ЮKassa. Это ошибка настройки, сообщи владельцу, повторять не нужно."
    if "rate" in text or "429" in text or "too many" in text:
        return "Слишком много запросов. Подожди и повтори проверку статуса позже."
    return "Не повторяй тот же вызов без изменений. Если причина непонятна, сообщи владельцу."


def _parse_result(result: Any) -> Any:
    structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if structured:
        return structured
    texts = [c.text for c in getattr(result, "content", []) or [] if getattr(c, "type", "") == "text"]
    raw = "\n".join(texts).strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"text": raw}


class StreamableHTTPTransport:
    """Подключение к MCP ЮKassa по Streamable HTTP через официальный SDK."""

    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        if not token:
            raise RuntimeError("Не задан YOOKASSA_MCP_TOKEN")
        self.url = url
        self._headers = {"Authorization": f"Bearer {token}"}
        self.timeout = timeout

    async def _with_session(self, fn):
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        timeout = httpx2.Timeout(self.timeout, read=max(self.timeout, 60.0))
        async with httpx2.AsyncClient(headers=self._headers, timeout=timeout) as http:
            async with streamable_http_client(self.url, http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await fn(session)

    async def list_tools(self) -> list[dict]:
        async def run(session):
            tools = await session.list_tools()
            return [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema}
                for t in tools.tools
            ]

        return await self._with_session(run)

    async def call(self, tool: str, arguments: dict) -> Any:
        async def run(session):
            result = await session.call_tool(tool, arguments)
            is_error = bool(getattr(result, "is_error", False) or getattr(result, "isError", False))
            return is_error, _parse_result(result)

        # Ошибку поднимаем вне сессии SDK, иначе она приходит обернутой в ExceptionGroup
        is_error, data = await self._with_session(run)
        if is_error:
            message = data.get("text") if isinstance(data, dict) else str(data)
            message = " ".join((message or "ошибка инструмента").split())
            raise MCPToolError(tool, message, hint_for(message))
        return data


class YooKassaMCP:
    """Тонкая обертка: таймауты, журнал вызовов, единые исключения."""

    def __init__(self, transport: MCPTransport, timeout: float = 30.0, audit=None) -> None:
        self.transport = transport
        self.timeout = timeout
        self._audit = audit

    def _log(self, event: str, data: dict) -> None:
        if self._audit:
            self._audit("mcp", event, data)

    async def call(self, tool: str, arguments: Optional[dict] = None) -> Any:
        arguments = arguments or {}
        self._log("call", {"tool": tool, "arguments": _redact(arguments)})
        try:
            result = await asyncio.wait_for(self.transport.call(tool, arguments), timeout=self.timeout)
        except MCPToolError as exc:
            self._log("error", {"tool": tool, "message": exc.message})
            raise
        except (asyncio.TimeoutError, OSError, ConnectionError) as exc:
            self._log("error", {"tool": tool, "message": type(exc).__name__})
            if tool in CREATING_TOOLS:
                raise MCPOutcomeUnknown(tool, type(exc).__name__) from exc
            raise MCPToolError(tool, "сервер не ответил", "Повтори проверку позже.") from exc
        self._log("result", {"tool": tool, "result": _summarize(result)})
        return result

    async def list_tools(self) -> list[dict]:
        return await self.transport.list_tools()

    # Удобные методы для кода (не для модели)
    async def create_payment(self, args: dict) -> dict:
        return await self.call("create_payment", args)

    async def create_invoice(self, args: dict) -> dict:
        return await self.call("create_invoice", args)

    async def get_payment(self, payment_id: str) -> dict:
        return await self.call("get_payment", {"id": payment_id})

    async def get_invoice(self, invoice_id: str) -> dict:
        return await self.call("get_invoice", {"id": invoice_id})

    async def get_payments(self, **filters: Any) -> dict:
        return await self.call("get_payments", filters)

    async def get_receipts(self, *, payment_id: Optional[str] = None, refund_id: Optional[str] = None) -> dict:
        args = {"payment_id": payment_id} if payment_id else {"refund_id": refund_id}
        return await self.call("get_receipts", args)


def _redact(arguments: dict) -> dict:
    """В журнал не пишем контакты покупателя целиком."""
    data = json.loads(json.dumps(arguments, default=str))
    customer = data.get("receipt", {}).get("customer") if isinstance(data.get("receipt"), dict) else None
    if isinstance(customer, dict):
        for key in ("email", "phone"):
            if customer.get(key):
                value = str(customer[key])
                customer[key] = value[:2] + "***" + value[-2:]
    return data


def _summarize(result: Any) -> Any:
    if isinstance(result, dict):
        keys = ("id", "status", "amount", "paid", "items", "next_cursor", "payment_method_id")
        summary = {k: result[k] for k in keys if k in result and k != "items"}
        if "items" in result and isinstance(result["items"], list):
            summary["items_count"] = len(result["items"])
        return summary or {"keys": sorted(result)[:10]}
    return {"type": type(result).__name__}
