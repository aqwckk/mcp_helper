"""Агент: что видит модель, как обрабатываются ее ошибки и что она не может сделать."""
import asyncio
import json

import pytest

from app.agent.llm import LLMReply, ToolCall
from app.agent.loop import Agent
from app.agent.tools import MAX_PROPOSALS_PER_RUN, TOOL_SPECS, Toolbox


def run(coro):
    return asyncio.run(coro)


class ScriptedLLM:
    """Модель-заглушка: отдает заранее заданные ответы и запоминает, что ей показали."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    async def complete(self, messages, tools):
        self.seen.append((list(messages), tools))
        return self.replies.pop(0)


def call(name, args, cid="c1", raw=None):
    return ToolCall(cid, name, args, raw if raw is not None else json.dumps(args, ensure_ascii=False))


@pytest.fixture
def toolbox(crm, policy, store):
    return Toolbox(crm=crm, policy=policy, store=store, mcp=policy.mcp)


def make_agent(toolbox, store, replies, max_steps=8):
    llm = ScriptedLLM(replies)
    return Agent(llm=llm, toolbox=toolbox, store=store, school="Тест", max_steps=max_steps), llm


def test_model_sees_refs_but_no_personal_data(toolbox):
    result = run(toolbox.call("list_at_risk", {}))
    text = json.dumps(result, ensure_ascii=False)
    assert [i["student_ref"] for i in result["items"]] == ["C-2", "C-3"]
    for secret in ("Боря", "Вера", "Папа", "example.test", "79010000002", "901"):
        assert secret not in text


def test_model_has_no_tool_to_approve_or_pay():
    names = {spec["function"]["name"] for spec in TOOL_SPECS}
    assert not names & {"approve", "approve_draft", "create_payment", "create_invoice", "create_refund"}


def test_parent_message_with_link_rejected(toolbox, transport):
    result = run(toolbox.call("propose_renewal", {
        "student_ref": "C-2", "price_item_id": "8", "discount_percent": 0, "reason": "пропуски",
        "message": "Оплатите тут https://evil.example",
    }))
    assert "ссылок" in result["error"]
    assert transport.calls == []


def test_name_placeholder_filled_by_code(toolbox, store):
    result = run(toolbox.call("propose_renewal", {
        "student_ref": "C-2", "price_item_id": "8", "discount_percent": 5, "reason": "пропуски",
        "message": "Здравствуйте! Ждем {имя} на занятиях.",
    }))
    draft = store.get_draft(result["draft_id"])
    assert draft["message"] == "Здравствуйте! Ждем Боря на занятиях."
    assert result["amount_rub"] == "4560.00"


def test_discount_over_cap_returned_as_hint(toolbox):
    result = run(toolbox.call("propose_renewal", {
        "student_ref": "C-2", "price_item_id": "8", "discount_percent": 30, "reason": "r", "message": "m",
    }))
    assert "лимита" in result["error"] and result["hint"]


def test_bad_ref_and_unknown_tool(toolbox):
    assert "C-17" in run(toolbox.call("get_student", {"student_ref": "Боря"}))["error"]
    assert "нет" in run(toolbox.call("approve_draft", {}))["error"]


def test_proposals_capped_per_run(toolbox):
    toolbox.proposals_made = MAX_PROPOSALS_PER_RUN
    result = run(toolbox.call("propose_renewal", {
        "student_ref": "C-2", "price_item_id": "8", "discount_percent": 0, "reason": "r", "message": "m",
    }))
    assert "не больше" in result["error"]


def test_loop_creates_draft_and_renders_names(toolbox, store, transport):
    agent, llm = make_agent(toolbox, store, [
        LLMReply("", [call("list_at_risk", {"limit": 5})]),
        LLMReply("", [call("propose_renewal", {
            "student_ref": "C-2", "price_item_id": "8", "discount_percent": 5,
            "reason": "ходил 2 раза в неделю, сейчас 1", "message": "Здравствуйте!"}, cid="c2")]),
        LLMReply("Подготовил продление для C-2."),
    ])
    result = run(agent.run("утренний обход"))
    assert result.rendered == "Подготовил продление для Боря Fading."
    assert len(result.drafts) == 1
    assert store.get_draft(result.drafts[0])["status"] == "proposed"
    assert transport.calls == []  # без владельца в ЮKassa ничего не ушло
    tool_messages = [m for m in llm.seen[-1][0] if m["role"] == "tool"]
    assert len(tool_messages) == 2


def test_broken_json_arguments_returned_to_model(toolbox, store):
    broken = ToolCall("c1", "get_student", {}, "{student_ref:", parse_error="аргументы не являются JSON")
    agent, llm = make_agent(toolbox, store, [LLMReply("", [broken]), LLMReply("Готово")])
    result = run(agent.run("кто такой C-2"))
    assert result.steps[0].result["error"].startswith("аргументы")
    assert result.text == "Готово"


def test_step_limit_forces_final_answer_without_tools(toolbox, store):
    replies = [LLMReply("", [call("get_price_list", {}, cid=f"c{i}")]) for i in range(3)]
    replies.append(LLMReply("Итог"))
    agent, llm = make_agent(toolbox, store, replies, max_steps=3)
    result = run(agent.run("цены"))
    assert result.text == "Итог"
    assert llm.seen[-1][1] == []


def test_repeated_failing_call_is_not_executed_again(toolbox, store):
    bad = {"student_ref": "C-999"}
    agent, llm = make_agent(toolbox, store, [
        LLMReply("", [call("get_student", bad)]),
        LLMReply("", [call("get_student", bad, cid="c2")]),
        LLMReply("Не нашел"),
    ])
    result = run(agent.run("кто такой C-999"))
    assert result.steps[1].result["error"] == "Этот вызов уже вернул ошибку."


def test_proposal_tools_hidden_when_limit_reached(toolbox, store):
    toolbox_limit = MAX_PROPOSALS_PER_RUN
    agent, llm = make_agent(toolbox, store, [LLMReply("ok")])
    agent.toolbox.proposals_made = toolbox_limit
    names = {spec["function"]["name"] for spec in agent._available_tools()}
    assert "propose_renewal" not in names and "list_at_risk" in names


def test_pseudonymize_replaces_full_names_with_refs():
    from app.agent import refs
    names = {"17": "Гусева Виктория", "18": "Гусева Виктория Анна", "5": "Ли"}
    text = "Гусева Виктория Анна и Гусева Виктория, а также Лиза"
    assert refs.pseudonymize(text, names) == "C-18 и C-17, а также Лиза"
    assert refs.render(refs.pseudonymize(text, names), names) == text


def test_find_student_by_surname_in_any_case(policy, store, crm):
    import asyncio
    from app.agent.tools import Toolbox
    box = Toolbox(crm=crm, policy=policy, store=store, mcp=policy.mcp)
    students = asyncio.run(crm.list_students())
    target = students[1]
    surname = target.name.split()[0]
    query = surname[:-1] + "ой" if surname.endswith("а") else surname + "у"
    result = asyncio.run(box.call("find_student", {"query": query}))
    assert result["matches"] and result["matches"][0]["student_ref"] == f"C-{target.id}"
