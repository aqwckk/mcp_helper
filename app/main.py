"""Веб-приложение агента: экран владельца, API и фоновые задачи."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.jobs import Jobs
from app.runtime import build_runtime
from app.web.api import router

STATIC = Path(__file__).parent / "web" / "static"
logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    runtime = build_runtime(settings)
    # Агент работает, только если владелец подключил его в CRM и не поставил на паузу
    connected = bool(runtime.store.get_state("connected", False))
    saved = runtime.store.get_state("agent_enabled", True)
    runtime.policy.enabled = connected and bool(saved) and settings.agent_enabled
    jobs = Jobs(runtime, watch_interval=settings.watch_interval_seconds)
    app.state.settings, app.state.runtime, app.state.jobs = settings, runtime, jobs
    if settings.scheduler_enabled:
        jobs.start()
    yield
    await jobs.stop()


app = FastAPI(title="Цифровой админ", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(router)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})
