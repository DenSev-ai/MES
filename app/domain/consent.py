"""Правила отметок о наличии согласий и рекламных ограничений (FR-08, MES-D162–MES-D179).

Домен не выполняет ввод-вывод. Реестр согласий в MES не ведётся (MES-D126):
хранится только отметка о наличии внешнего документа и её дата. Содержимое
документов, версии текстов и персональные данные не сохраняются (MES-D168).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .legal import LEGAL_BASIS

PURPOSES: dict[str, str] = {
    "parent_data": "Данные родителя",
    "child_data": "Данные ребёнка",
    "photo": "Фотографии",
    "ads": "Рекламные сообщения",
    "processing_order": "Поручение на обработку",
}

STATE_LABELS: dict[str, str] = {
    "present": "Отметка есть",
    "confirmed": "Подтверждено оператором",
    "revoked": "Отмечен отзыв",
    "absent": "Отметки нет",
}


@dataclass(frozen=True)
class ConsentState:
    """Состояние отметки по одной цели."""

    purpose: str
    state: str                 # present | confirmed | revoked | absent
    needs_confirmation: bool
    allowed: bool
    reason: str

    @property
    def label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)


def mark_state(row: Mapping[str, Any] | None) -> str:
    """Состояние по строке `consent_mark`: present, revoked или absent."""
    if row is None:
        return "absent"
    if row["revoked_marked_at"]:
        return "revoked"
    return "present" if int(row["has_document"]) else "absent"


def consent_state(purpose: str, row: Mapping[str, Any] | None) -> ConsentState:
    """Оценивает, разрешено ли действие по цели с учётом отметки и отзыва.

    После отзыва или при отсутствии отметки действие требует отдельного
    подтверждения оператора; подтверждение действует до следующего отзыва
    (MES-D173–MES-D175) и в журнал не записывается (MES-D178).
    """
    state = mark_state(row)
    confirmed = bool(row["operator_confirmed_at"]) if row is not None else False
    if state == "present":
        return ConsentState(purpose, "present", False, True, "")
    if confirmed:
        return ConsentState(purpose, "confirmed", False, True, "")
    if state == "revoked":
        reason = (
            "Отмечен отзыв согласия: рекламное действие возможно только после "
            "отдельного подтверждения оператора (MES-D173)."
        )
    else:
        reason = (
            "Нет отметки о наличии согласия: рекламное действие возможно только "
            "после отметки или отдельного подтверждения оператора (MES-D177)."
        )
    return ConsentState(purpose, state, True, False, reason)


def block_reason(purpose: str, state: ConsentState, action: str) -> str:
    """Текст отказа: причина, последствие действия без согласия и нормы (MES-D198)."""
    title = PURPOSES.get(purpose, purpose)
    if state.reason:
        head = f"{action} заблокировано. {title}: {state.reason}"
    else:
        head = f"{action} заблокировано: нет отметки о согласии по цели «{title}»."
    basis = LEGAL_BASIS.get(purpose)
    if basis is None:
        return head
    return f"{head} {basis.consequence} Основание: {basis.norms}."
