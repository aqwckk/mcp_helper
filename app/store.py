"""Хранилище агента: черновики действий, операции ЮKassa и журнал.

SQLite выбран намеренно: агенту нужна маленькая надежная база без отдельного
сервера. Защита от повторов сделана ограничениями в базе, а не только кодом:
- у одного предмета (ученик, группа) не может быть двух активных черновиков
  одного вида (уникальный частичный индекс по dedupe_key);
- одна операция ЮKassa привязана ровно к одному черновику и одной позиции.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator, Optional

ACTIVE_DRAFT_STATUSES = ("proposed", "approved", "executing")

SCHEMA = """
CREATE TABLE IF NOT EXISTS drafts (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    status       TEXT NOT NULL,
    subject_ref  TEXT NOT NULL,
    dedupe_key   TEXT NOT NULL,
    title        TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT '',
    message      TEXT NOT NULL DEFAULT '',
    payload      TEXT NOT NULL,
    total_amount TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    decided_at   TEXT,
    executed_at  TEXT,
    error        TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS drafts_one_active
    ON drafts(dedupe_key) WHERE status IN ('proposed', 'approved', 'executing');

CREATE TABLE IF NOT EXISTS operations (
    id               TEXT PRIMARY KEY,
    draft_id         TEXT NOT NULL REFERENCES drafts(id),
    line_ref         TEXT NOT NULL,
    kind             TEXT NOT NULL,
    subject_ref      TEXT NOT NULL,
    amount           TEXT NOT NULL,
    status           TEXT NOT NULL,
    confirmation_url TEXT,
    crm_applied      INTEGER NOT NULL DEFAULT 0,
    receipt_status   TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    last_error       TEXT,
    UNIQUE(draft_id, line_ref)
);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT NOT NULL,
    actor  TEXT NOT NULL,
    event  TEXT NOT NULL,
    data   TEXT NOT NULL
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Не удалось сериализовать {type(value).__name__}")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=_json_default)


class DuplicateDraft(Exception):
    """Для этого предмета уже есть активный черновик того же вида."""


class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._memory_conn: Optional[sqlite3.Connection] = None
        if path == ":memory:":
            self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._memory_conn.row_factory = sqlite3.Row
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(operations)").fetchall()}
            for column in ("reminded_at", "followup_draft_id"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE operations ADD COLUMN {column} TEXT")

    # -------------------------------------------------------------- состояние
    def get_state(self, key: str, default: Any = None) -> Any:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_state(self, key: str, value: Any) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, dumps(value)),
            )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            yield self._memory_conn
            self._memory_conn.commit()
            return
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ----------------------------------------------------------------- журнал
    def audit(self, actor: str, event: str, data: Optional[dict] = None) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO audit(ts, actor, event, data) VALUES (?, ?, ?, ?)",
                (utcnow(), actor, event, dumps(data or {})),
            )

    def recent_audit(self, limit: int = 100) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    # -------------------------------------------------------------- черновики
    def create_draft(
        self,
        *,
        kind: str,
        subject_ref: str,
        dedupe_key: str,
        title: str,
        reason: str,
        message: str,
        payload: dict,
        total_amount: Decimal,
    ) -> dict:
        draft_id = uuid.uuid4().hex[:12]
        try:
            with self.connect() as conn:
                conn.execute(
                    """INSERT INTO drafts(id, kind, status, subject_ref, dedupe_key, title, reason,
                                          message, payload, total_amount, created_at)
                       VALUES (?, ?, 'proposed', ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (draft_id, kind, subject_ref, dedupe_key, title, reason, message,
                     dumps(payload), str(total_amount), utcnow()),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateDraft(dedupe_key) from exc
        return self.get_draft(draft_id)

    def get_draft(self, draft_id: str) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        return _draft(row) if row else None

    def list_drafts(self, statuses: Optional[tuple[str, ...]] = None, limit: int = 200) -> list[dict]:
        query = "SELECT * FROM drafts"
        params: list[Any] = []
        if statuses:
            query += f" WHERE status IN ({','.join('?' * len(statuses))})"
            params.extend(statuses)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [_draft(r) for r in rows]

    def active_draft_for(self, dedupe_key: str) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM drafts WHERE dedupe_key = ? AND status IN ('proposed','approved','executing')",
                (dedupe_key,),
            ).fetchone()
        return _draft(row) if row else None

    def transition(self, draft_id: str, from_status: str, to_status: str, error: Optional[str] = None) -> bool:
        """Атомарный переход статуса. False, если черновик уже в другом статусе (двойной клик, гонка)."""
        column = {"approved": "decided_at", "rejected": "decided_at", "done": "executed_at"}.get(to_status)
        sets = "status = ?, error = ?"
        params: list[Any] = [to_status, error]
        if column:
            sets += f", {column} = ?"
            params.append(utcnow())
        params.extend([draft_id, from_status])
        with self.connect() as conn:
            cur = conn.execute(f"UPDATE drafts SET {sets} WHERE id = ? AND status = ?", params)
        return cur.rowcount == 1

    # --------------------------------------------------------------- операции
    def add_operation(
        self,
        *,
        operation_id: str,
        draft_id: str,
        line_ref: str,
        kind: str,
        subject_ref: str,
        amount: Decimal,
        status: str,
        confirmation_url: Optional[str],
    ) -> None:
        now = utcnow()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO operations(id, draft_id, line_ref, kind, subject_ref, amount, status,
                                          confirmation_url, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (operation_id, draft_id, line_ref, kind, subject_ref, str(amount), status,
                 confirmation_url, now, now),
            )

    def operation_for_line(self, draft_id: str, line_ref: str) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM operations WHERE draft_id = ? AND line_ref = ?", (draft_id, line_ref)
            ).fetchone()
        return dict(row) if row else None

    def update_operation(self, operation_id: str, **fields: Any) -> None:
        allowed = {"status", "crm_applied", "receipt_status", "last_error", "confirmation_url", "reminded_at",
                   "followup_draft_id"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Нельзя менять поля операции: {sorted(unknown)}")
        fields["updated_at"] = utcnow()
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.connect() as conn:
            conn.execute(f"UPDATE operations SET {sets} WHERE id = ?", [*fields.values(), operation_id])

    def list_operations(self, *, open_only: bool = False, draft_id: Optional[str] = None) -> list[dict]:
        query = "SELECT * FROM operations WHERE 1 = 1"
        params: list[Any] = []
        if open_only:
            query += " AND (status IN ('pending', 'waiting_for_capture') OR (status = 'succeeded' AND crm_applied = 0))"
        if draft_id:
            query += " AND draft_id = ?"
            params.append(draft_id)
        query += " ORDER BY created_at"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    def get_operation(self, operation_id: str) -> Optional[dict]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM operations WHERE id = ?", (operation_id,)).fetchone()
        return dict(row) if row else None

    def operations_to_watch(self) -> list[dict]:
        """Операции, по которым планировщику еще есть что делать."""
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM operations
                   WHERE status IN ('pending', 'waiting_for_capture')
                      OR (status = 'succeeded' AND crm_applied = 0)
                      OR (status = 'canceled' AND followup_draft_id IS NULL AND kind = 'payment')
                   ORDER BY created_at"""
            ).fetchall()
        return [dict(r) for r in rows]

    def update_proposed_draft(self, draft_id: str, *, payload: dict, total_amount: Decimal, message: str) -> bool:
        """Правка владельцем до подтверждения. Только для черновика в статусе proposed."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE drafts SET payload = ?, total_amount = ?, message = ? WHERE id = ? AND status = 'proposed'",
                (dumps(payload), str(total_amount), message, draft_id),
            )
        return cur.rowcount == 1

    def amount_created_since(self, since_iso: str) -> Decimal:
        """Сколько денег агент выставил с указанного момента. Для дневного лимита."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT amount FROM operations WHERE created_at >= ? AND status != 'canceled'", (since_iso,)
            ).fetchall()
        return sum((Decimal(r["amount"]) for r in rows), Decimal("0"))


def _draft(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["payload"] = json.loads(data["payload"])
    data["total_amount"] = Decimal(data["total_amount"])
    return data
