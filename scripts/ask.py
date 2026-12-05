"""Запрос к агенту из терминала: python -m scripts.ask "текст" или --scan для утреннего обхода."""
from __future__ import annotations

import argparse
import asyncio
import json

from app.config import get_settings
from app.runtime import build_runtime


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("request", nargs="?", default="")
    parser.add_argument("--scan", action="store_true", help="утренний обход")
    parser.add_argument("--trace", action="store_true", help="показать вызовы инструментов")
    args = parser.parse_args()
    runtime = build_runtime(get_settings())
    agent = runtime.agent
    result = await (agent.morning_scan() if args.scan else agent.run(args.request))
    if args.trace:
        for step in result.steps:
            print(f"-> {step.tool}({json.dumps(step.arguments, ensure_ascii=False)}) {step.seconds}s")
            print("   ", json.dumps(step.result, ensure_ascii=False, default=str)[:300])
    print(result.rendered)
    print(f"\n[черновики: {result.drafts}; вызовов модели: {result.llm_calls}; токены: {result.usage}]")
    if result.error:
        print("[ошибка]", result.error)


if __name__ == "__main__":
    asyncio.run(main())
