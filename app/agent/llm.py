"""Клиент языковой модели.

Используется любой OpenAI-совместимый провайдер: Cloud.ru Foundation Models,
GigaChat через совместимый шлюз, YandexGPT, локальная модель в vLLM или Ollama.
Данные школы не уходят за пределы выбранного провайдера, а персональные данные
модель не получает вовсе (см. app.agent.refs).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    raw_arguments: str = ""
    parse_error: Optional[str] = None


@dataclass
class LLMReply:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict = field(default_factory=dict)


def tidy(text: str) -> str:
    """Типографика школы: без длинного тире и буквы ё."""
    return (text or "").replace(" — ", ", ").replace("—", "-").replace("ё", "е").replace("Ё", "Е").strip()


class LLMError(RuntimeError):
    """Модель недоступна или вернула ответ, который нельзя разобрать."""


class LLM(Protocol):
    async def complete(self, messages: list[dict], tools: list[dict]) -> LLMReply: ...


def _parse_arguments(raw: str) -> tuple[dict, Optional[str]]:
    if not raw:
        return {}, None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {}, f"аргументы не являются JSON: {exc.msg}"
    if not isinstance(value, dict):
        return {}, "аргументы должны быть JSON-объектом"
    return value, None


class OpenAICompatibleLLM:
    def __init__(self, *, base_url: str, api_key: str, model: str, timeout: float, max_tokens: int = 2000,
                 thinking: bool = False) -> None:
        if not api_key:
            raise LLMError("Не задан LLM_API_KEY")
        from openai import AsyncOpenAI

        self.model = model
        self.max_tokens = max_tokens
        # chat_template_kwargs понимают vLLM и совместимые хостинги Qwen; остальные поле игнорируют
        self.extra_body = None if thinking else {"chat_template_kwargs": {"enable_thinking": False}}
        self._client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=1)

    async def complete(self, messages: list[dict], tools: list[dict]) -> LLMReply:
        try:
            response = await self._client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=tools or None,
                temperature=0.2,
                max_tokens=self.max_tokens,
                extra_body=self.extra_body,
            )
        except Exception as exc:  # сеть, лимиты, 5xx провайдера
            raise LLMError(f"{type(exc).__name__}: {str(exc)[:200]}") from exc
        if not response.choices:
            raise LLMError("пустой ответ модели")
        message = response.choices[0].message
        calls = []
        for call in message.tool_calls or []:
            arguments, error = _parse_arguments(call.function.arguments or "")
            calls.append(ToolCall(call.id, call.function.name, arguments, call.function.arguments or "", error))
        usage = {}
        if response.usage:
            usage = {"prompt": response.usage.prompt_tokens, "completion": response.usage.completion_tokens}
        content = tidy(THINK_BLOCK.sub("", message.content or ""))
        return LLMReply(content=content, tool_calls=calls, usage=usage)


def build_llm(settings: Any) -> LLM:
    provider = settings.llm_provider
    if provider != "openai_compatible":
        raise LLMError(f"Неизвестный LLM_PROVIDER: {provider}")
    return OpenAICompatibleLLM(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key.get_secret_value(),
        model=settings.llm_model,
        timeout=settings.llm_timeout_seconds,
        max_tokens=settings.llm_max_tokens,
        thinking=settings.llm_thinking,
    )
