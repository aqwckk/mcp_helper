"""Псевдонимы учеников для модели.

Модель видит только ссылки вида C-17: без имен, телефонов и email. Имена
подставляет код, когда показывает ответ владельцу.
"""
from __future__ import annotations

import re
from typing import Mapping, Optional

PREFIX = "C-"
REF_PATTERN = re.compile(r"\bC-([0-9A-Za-z_]+)\b")


def to_ref(student_id: str) -> str:
    return f"{PREFIX}{student_id}"


def from_ref(ref: str) -> Optional[str]:
    ref = (ref or "").strip()
    if not ref.startswith(PREFIX) or len(ref) <= len(PREFIX):
        return None
    return ref[len(PREFIX):]


def render(text: str, names: Mapping[str, str]) -> str:
    """Заменить ссылки C-17 на имена для владельца. Неизвестные ссылки остаются как есть."""

    def replace(match: re.Match) -> str:
        name = names.get(match.group(1))
        return name if name else match.group(0)

    return REF_PATTERN.sub(replace, text or "")
