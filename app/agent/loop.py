"""Цикл агента: модель выбирает инструменты, код их выполняет и возвращает результат.

Ограничения цикла:
- не больше max_steps обращений к модели за один запрос;
- каждый вызов инструмента пишется в журнал;
- если шаги кончились, модель получает последний запрос без инструментов и подводит итог.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Optional

from app.agent import prompts, refs
from app.agent.llm import LLM, LLMError, ToolCall
from app.agent.tools import PROPOSAL_TOOLS, TOOL_SPECS, Toolbox
from app.risk.signals import rank
from app.store import Store

MAX_TOOL_RESULT_CHARS = 12000


@dataclass
class Step:
    tool: str
    arguments: dict
    result: dict
    seconds: float


@dataclass
class AgentResult:
    text: str  # ответ модели со ссылками C-17
    rendered: str  # то же с именами, для владельца
    steps: list[Step] = field(default_factory=list)
    drafts: list[str] = field(default_factory=list)
    llm_calls: int = 0
    usage: dict = field(default_factory=lambda: {"prompt": 0, "completion": 0})
    error: Optional[str] = None


def _assistant_message(content: str, calls: list[ToolCall]) -> dict:
    message: dict = {"role": "assistant", "content": content or ""}
    if calls:
        message["tool_calls"] = [
            {"id": c.id, "type": "function",
             "function": {"name": c.name, "arguments": c.raw_arguments or json.dumps(c.arguments, ensure_ascii=False)}}
            for c in calls
        ]
    return message


def _tool_content(result: dict) -> str:
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + '..."} (обрезано, сузь запрос)'
    return text


class Agent:
    def __init__(self, *, llm: LLM, toolbox: Toolbox, store: Store, school: str, max_steps: int = 8) -> None:
        self.llm = llm
        self.toolbox = toolbox
        self.store = store
        self.school = school
        self.max_steps = max_steps

    async def run(self, request: str, history: Optional[list[dict]] = None, actor: str = "owner") -> AgentResult:
        today = self.toolbox.crm.today()
        system = prompts.system_prompt(self.school, today, self.toolbox.policy.limits.discount_cap_percent)
        # В истории и в вопросе владельца могут быть имена: модели отдаем только ссылки
        names = {s.id: s.name for s in await self.toolbox.crm.list_students()}
        safe_history = [{"role": m["role"], "content": refs.pseudonymize(m["content"], names)} for m in history or []]
        messages: list[dict] = [{"role": "system", "content": system}, *safe_history,
                                {"role": "user", "content": refs.pseudonymize(request, names)}]
        result = AgentResult(text="", rendered="")
        failed: set[tuple[str, str]] = set()
        self.toolbox.proposals_made = 0
        self.toolbox.created_drafts = []
        self.store.audit(actor, "agent_request", {"request": request[:500]})

        try:
            for step in range(self.max_steps + 1):
                last = step == self.max_steps
                if last:
                    messages.append({"role": "user", "content": "Шаги закончились. Подведи итог тем, что уже известно."})
                reply = await self.llm.complete(messages, [] if last else self._available_tools())
                result.llm_calls += 1
                for key in ("prompt", "completion"):
                    result.usage[key] += reply.usage.get(key, 0) or 0
                if not reply.tool_calls or last:
                    result.text = reply.content
                    break
                messages.append(_assistant_message(reply.content, reply.tool_calls))
                for call in reply.tool_calls:
                    started = time.monotonic()
                    signature = (call.name, json.dumps(call.arguments, sort_keys=True, ensure_ascii=False))
                    if call.parse_error:
                        output = {"error": call.parse_error, "hint": "Передай аргументы корректным JSON-объектом."}
                    elif signature in failed:
                        output = {"error": "Этот вызов уже вернул ошибку.", "hint": "Не повторяй его. Измени аргументы или переходи к ответу."}
                    else:
                        output = await self.toolbox.call(call.name, call.arguments)
                    if "error" in output:
                        failed.add(signature)
                    seconds = round(time.monotonic() - started, 2)
                    result.steps.append(Step(call.name, call.arguments, output, seconds))
                    self.store.audit("agent", "tool_call", {
                        "tool": call.name, "arguments": call.arguments,
                        "ok": "error" not in output, "error": output.get("error"), "seconds": seconds,
                    })
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": _tool_content(output)})
        except LLMError as exc:
            result.error = f"Модель недоступна: {exc}"
            self.store.audit("system", "llm_error", {"error": str(exc)})

        result.drafts = list(self.toolbox.created_drafts)
        if not result.text and result.error:
            result.text = "Не удалось получить ответ модели. Черновики, созданные до сбоя, сохранены."
        names = {s.id: s.name for s in await self.toolbox.crm.list_students()}
        result.rendered = refs.render(result.text, names)
        self.store.audit("agent", "agent_answer", {
            "drafts": result.drafts, "steps": len(result.steps), "llm_calls": result.llm_calls, "usage": result.usage,
        })
        return result

    def _available_tools(self) -> list[dict]:
        if self.toolbox.proposals_left > 0:
            return TOOL_SPECS
        return [spec for spec in TOOL_SPECS if spec["function"]["name"] not in PROPOSAL_TOOLS]

    async def morning_scan(self) -> AgentResult:
        result = await self.run(prompts.MORNING_SCAN, actor="scheduler")
        # Факты сводки считает код: модель может ошибиться в счете
        students = await self.toolbox.crm.list_students()
        at_risk = rank(students, self.toolbox.crm.today())
        names = {s.id: s.name for s in students}
        drafts = [self.store.get_draft(d) for d in result.drafts]
        lines = [f"В зоне риска {len(at_risk)} из {len(students)} учеников. Новых черновиков: {len(drafts)}."]
        for draft in drafts:
            lines.append(f"- {names.get(draft['subject_ref'], draft['subject_ref'])}: {draft['title']}, "
                         f"{draft['total_amount']} руб.")
        header = "\n".join(lines)
        result.text = f"{header}\n\n{result.text}".strip()
        result.rendered = f"{header}\n\n{result.rendered}".strip()
        return result
