"""Правила клиентского цикла обращения (FR-03, MES-D146–MES-D152).

Домен не выполняет ввод-вывод. Допустимые переходы хранятся здесь
централизованно: обычный путь «Новое → В работе → Пробное назначено →
Пробное проведено → Записан → Клиент» и согласованные исключения
(прямая запись из «В работе», отказ и повторное открытие в той же карточке,
смена группы до записи, «Клиент» после фактической оплаты).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

STATUSES: tuple[str, ...] = (
    "new",
    "in_progress",
    "trial_scheduled",
    "trial_done",
    "enrolled",
    "refused",
    "client",
)

STATUS_LABELS: dict[str, str] = {
    "new": "Новое",
    "in_progress": "В работе",
    "trial_scheduled": "Пробное назначено",
    "trial_done": "Пробное проведено",
    "enrolled": "Записан",
    "refused": "Отказ",
    "client": "Клиент",
}

# Незавершённые обращения: результат ещё не получен (FR-03, FR-04).
UNFINISHED_STATUSES: tuple[str, ...] = ("new", "in_progress", "trial_scheduled", "trial_done", "enrolled")

# Смена группы разрешена только до записи (MES-D151).
GROUP_CHANGE_STATUSES: tuple[str, ...] = ("new", "in_progress", "trial_scheduled", "trial_done")

CHANNELS: dict[str, str] = {
    "phone": "Телефон",
    "whatsapp": "WhatsApp",
    "telegram": "Telegram",
}

# Подписи событий истории обращения (MES-D152).
EVENT_LABELS: dict[str, str] = {
    "created": "Карточка создана",
    "in_progress": "Взято в работу",
    "trial_scheduled": "Назначено пробное занятие",
    "trial_done": "Пробное занятие проведено",
    "enrolled": "Запись в группу",
    "refused": "Отказ",
    "reopened": "Открыто повторно",
    "client": "Перевод в клиента",
    "group_changed": "Смена группы",
    "reminder_shown": "Показано напоминание",
}


@dataclass(frozen=True)
class Action:
    """Разрешённое действие оператора и его результат."""

    key: str
    label: str
    sources: tuple[str, ...]
    target: str
    event: str
    requires_payment: bool = False


ACTIONS: tuple[Action, ...] = (
    Action("start", "Взять в работу", ("new",), "in_progress", "in_progress"),
    Action("schedule_trial", "Назначить пробное занятие", ("in_progress",), "trial_scheduled",
           "trial_scheduled"),
    Action("trial_done", "Отметить пробное проведённым", ("trial_scheduled",), "trial_done",
           "trial_done"),
    Action("enroll", "Записать в группу", ("in_progress", "trial_done"), "enrolled", "enrolled"),
    Action("refuse", "Отметить отказ", ("new", "in_progress", "trial_scheduled", "trial_done"),
           "refused", "refused"),
    Action("reopen", "Открыть повторно", ("refused",), "in_progress", "reopened"),
    Action("client", "Перевести в клиента", ("enrolled",), "client", "client",
           requires_payment=True),
)

ACTIONS_BY_KEY: dict[str, Action] = {action.key: action for action in ACTIONS}


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def actions_for(status: str) -> list[Action]:
    """Действия, доступные в текущем статусе карточки."""
    return [action for action in ACTIONS if status in action.sources]


def action_for(status: str, key: str) -> Action:
    """Проверяет допустимость перехода и возвращает действие."""
    action = ACTIONS_BY_KEY.get(key)
    if action is None:
        raise ValueError("Неизвестное действие")
    if status not in action.sources:
        raise ValueError(
            f"Действие «{action.label}» недоступно в статусе «{status_label(status)}»"
        )
    return action


def can_change_group(status: str) -> bool:
    return status in GROUP_CHANGE_STATUSES


def parse_action_date(raw: str | date | None) -> str | None:
    """Дата следующего действия в формате ГГГГ-ММ-ДД; пусто — нет действия."""
    if raw is None:
        return None
    if isinstance(raw, date):
        return raw.isoformat()
    text = str(raw).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueError("Дата следующего действия указывается в формате ГГГГ-ММ-ДД") from exc


def next_action_overdue(next_action_date: str | None, today_iso: str) -> bool:
    """Просрочено ли следующее действие на текущую дату по Москве."""
    if not next_action_date:
        return False
    return str(next_action_date)[:10] < today_iso
