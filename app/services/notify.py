"""Очередь уведомлений: состояния, повторы и доставка (FR-10, MES-D041, MES-D241).

Правила, согласованные в MES-D241:
- постановка события в очередь транзакционна, `event_id` — ключ дедупликации;
- `attempts` — фактическое число начатых внешних отправок;
- при первой временной ошибке назначается ровно один повтор через 10 минут,
  после второй временной ошибки автоматических повторов нет;
- постоянная ошибка не повторяется;
- неопределённый результат переводится в `uncertain` без автоматического повтора;
- при старте приложения незавершённый `sending` переводится в `uncertain`;
- `uncertain` виден оператору до ручного решения;
- канал выключен или не настроен: внешней отправки нет, срочное событие
  остаётся в «Требует внимания» со статусом `fallback`.

Секреты и персональные данные в сообщения, журнал и отчёт не попадают:
текст проходит `sanitize_text`, пароль и токен не логируются.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from ..adapters.email_smtp import (
    DEFAULT_ADDRESS,
    DEFAULT_USER,
    SMTP_HOST,
    SMTP_PORT,
    SMTP_TIMEOUT,
    SmtpConfig,
    SmtpEmailAdapter,
)
from ..adapters.telegram import TelegramAdapter
from ..config import Settings
from ..infra.clock import Clock
from ..infra.db import fetch_all, fetch_one, transaction
from ..infra.logging import Journal
from ..infra.sanitize import sanitize_text
from ..infra.secrets import SecretStore
from .business import get_setting, set_setting

STATUS_QUEUED = "queued"
STATUS_SENDING = "sending"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"
STATUS_FALLBACK = "fallback"
STATUS_UNCERTAIN = "uncertain"

# Ручная отправка сформированного технического отчёта (MES-D242): запись
# проходит через ту же очередь и тот же адаптер SMTP, отдельного пути нет.
TYPE_REPORT_EMAIL = "tech_report.email"
REPORT_EVENT_PREFIX = "report.email"

URGENT = "urgent"
NORMAL = "normal"

RETRY_DELAY_MINUTES = 10
MAX_ATTEMPTS = 2
MODULE = "MOD-NOTIFY"

SECRET_SMTP_PASSWORD = "smtp_password"
SECRET_TELEGRAM_TOKEN = "telegram_bot_token"
SECRET_TELEGRAM_CHAT_ID = "telegram_chat_id"

SETTING_EMAIL_ENABLED = "notify.email.enabled"
SETTING_TELEGRAM_ENABLED = "notify.telegram.enabled"
SETTING_SMTP_HOST = "notify.smtp.host"
SETTING_SMTP_PORT = "notify.smtp.port"
SETTING_SMTP_USER = "notify.smtp.user"
SETTING_EMAIL_FROM = "notify.email.from"
SETTING_EMAIL_TO = "notify.email.to"
SETTING_SMTP_TIMEOUT = "notify.smtp.timeout"

STATE_LABELS: dict[str, str] = {
    STATUS_QUEUED: "Ожидает отправки",
    STATUS_SENDING: "Отправляется",
    STATUS_SENT: "Отправлено",
    STATUS_FAILED: "Ошибка",
    STATUS_FALLBACK: "Внутренний резерв («Требует внимания»)",
    STATUS_UNCERTAIN: "Неопределённый результат",
}

CHANNEL_LABELS = {"email": "Электронная почта", "telegram": "Telegram"}


class NotifyError(ValueError):
    pass


def state_label(row: sqlite3.Row | dict[str, Any]) -> str:
    """Подпись состояния для интерфейса; назначенный повтор виден отдельно."""
    status = row["status"] if not isinstance(row, dict) else row.get("status")
    next_attempt = row["next_attempt_at"] if not isinstance(row, dict) else row.get("next_attempt_at")
    if status == STATUS_QUEUED and next_attempt:
        return "Повтор назначен"
    return STATE_LABELS.get(str(status), str(status))


def _flag(conn: sqlite3.Connection, key: str, default: bool = False) -> bool:
    raw = get_setting(conn, key)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def set_flag(conn: sqlite3.Connection, key: str, value: bool, now_iso: str) -> None:
    set_setting(conn, key, "1" if value else "0", now_iso)


def _text_setting(conn: sqlite3.Connection, key: str, default: str) -> str:
    raw = get_setting(conn, key)
    return str(raw).strip() if raw not in (None, "") else default


def _int_setting(conn: sqlite3.Connection, key: str, default: int) -> int:
    try:
        return int(str(get_setting(conn, key)).strip())
    except (TypeError, ValueError):
        return default


def smtp_config(conn: sqlite3.Connection) -> SmtpConfig:
    """Несекретные параметры SMTP: провайдер Яндекс, SSL, порт 465 (MES-D038)."""
    port = _int_setting(conn, SETTING_SMTP_PORT, SMTP_PORT)
    timeout = _int_setting(conn, SETTING_SMTP_TIMEOUT, SMTP_TIMEOUT)
    return SmtpConfig(
        host=_text_setting(conn, SETTING_SMTP_HOST, SMTP_HOST),
        port=port if 1 <= port <= 65535 else SMTP_PORT,
        user=_text_setting(conn, SETTING_SMTP_USER, DEFAULT_USER),
        sender=_text_setting(conn, SETTING_EMAIL_FROM, DEFAULT_ADDRESS),
        recipient=_text_setting(conn, SETTING_EMAIL_TO, DEFAULT_ADDRESS),
        timeout=min(max(timeout, 5), 30),
    )


def channel_status(conn: sqlite3.Connection, settings: Settings) -> dict[str, dict[str, Any]]:
    """Состояние каналов без раскрытия значений секретов (только «задан/не задан»)."""
    store = SecretStore(settings.secrets_path)
    email_secret = bool(store.get(SECRET_SMTP_PASSWORD))
    telegram_token = bool(store.get(SECRET_TELEGRAM_TOKEN))
    telegram_chat = bool(store.get(SECRET_TELEGRAM_CHAT_ID))
    email_enabled = _flag(conn, SETTING_EMAIL_ENABLED)
    telegram_enabled = _flag(conn, SETTING_TELEGRAM_ENABLED)
    email_ready = email_enabled and email_secret
    telegram_ready = telegram_enabled and telegram_token and telegram_chat
    return {
        "email": {
            "label": CHANNEL_LABELS["email"],
            "enabled": email_enabled,
            "configured": email_secret,
            "ready": email_ready,
            "reason": "" if email_ready else ("не настроен" if not email_secret else "отключён"),
        },
        "telegram": {
            "label": CHANNEL_LABELS["telegram"],
            "enabled": telegram_enabled,
            "configured": bool(telegram_token and telegram_chat),
            "ready": telegram_ready,
            "reason": "" if telegram_ready else (
                "не настроен" if not (telegram_token and telegram_chat) else "отключён"
            ),
        },
    }


def build_adapters(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    """Готовые к работе адаптеры. Выключенный или ненастроенный канал — None."""
    store = SecretStore(settings.secrets_path)
    adapters: dict[str, Any] = {"email": None, "telegram": None}
    if _flag(conn, SETTING_EMAIL_ENABLED):
        password = store.get(SECRET_SMTP_PASSWORD)
        if password:
            adapters["email"] = SmtpEmailAdapter(smtp_config(conn), password)
    if _flag(conn, SETTING_TELEGRAM_ENABLED):
        token = store.get(SECRET_TELEGRAM_TOKEN)
        chat_id = store.get(SECRET_TELEGRAM_CHAT_ID)
        if token and chat_id:
            adapters["telegram"] = TelegramAdapter(token, chat_id)
    return adapters


def _payload_text(payload: dict[str, Any]) -> tuple[str, str]:
    """Безопасные тема и текст: без персональных данных и секретов."""
    subject = sanitize_text(str(payload.get("subject") or "")).strip()
    text = sanitize_text(str(payload.get("text") or "")).strip()
    if not text:
        text = subject or "Служебное уведомление MES"
    return subject or "MES: служебное уведомление", text


def enqueue(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    type: str,
    severity: str,
    channel: str,
    payload: dict[str, Any],
    now_iso: str,
    business_id: int | None = None,
) -> tuple[int, bool]:
    """Ставит событие в очередь. Повторный `event_id` не создаёт дубль.

    Возвращает идентификатор записи и признак создания новой.
    """
    if severity not in {URGENT, NORMAL}:
        raise NotifyError("Недопустимая срочность уведомления")
    if channel not in {"email", "telegram"}:
        raise NotifyError("Недопустимый канал уведомления")
    clean_id = (event_id or "").strip()
    if not clean_id:
        raise NotifyError("Не указан идентификатор события")
    safe_payload = json.dumps(
        {key: sanitize_text(str(value)) for key, value in payload.items()},
        ensure_ascii=False,
        sort_keys=True,
    )
    with transaction(conn):
        existing = fetch_one(
            conn, "SELECT id FROM notification WHERE event_id = ?", (clean_id,)
        )
        if existing is not None:
            return int(existing["id"]), False
        cursor = conn.execute(
            "INSERT INTO notification (business_id, event_id, type, severity, channel,"
            " payload, status, attempts, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,0,?,?)",
            (
                business_id,
                clean_id,
                (type or "event")[:120],
                severity,
                channel,
                safe_payload,
                STATUS_QUEUED,
                now_iso,
                now_iso,
            ),
        )
    return int(cursor.lastrowid), True


def raise_urgent(
    conn: sqlite3.Connection,
    journal: Journal,
    clock: Clock,
    *,
    event_id: str,
    type: str,
    message: str,
    details: dict[str, Any] | None = None,
    business_id: int | None = None,
) -> tuple[int, bool]:
    """Срочное событие: сразу в «Требует внимания» и в очередь Telegram (MES-D139)."""
    text = sanitize_text(message)
    if details:
        extra = "; ".join(f"{key}: {value}" for key, value in sorted(details.items()))
        text = f"{text} ({sanitize_text(extra)})" if extra else text
    payload = {"subject": f"MES: срочное событие {type}", "text": text}
    notification_id, created = enqueue(
        conn,
        event_id=event_id,
        type=type,
        severity=URGENT,
        channel="telegram",
        payload=payload,
        now_iso=clock.now_iso(),
        business_id=business_id,
    )
    if created:
        journal.tech(
            "warning",
            MODULE,
            "notify.queued",
            "Срочное событие поставлено в очередь",
            {"notification_id": notification_id, "type": type},
        )
    return notification_id, created


def recover_incomplete(conn: sqlite3.Connection, clock: Clock, journal: Journal | None = None) -> int:
    """Незавершённая отправка после перезапуска переводится в `uncertain`."""
    with transaction(conn):
        cursor = conn.execute(
            "UPDATE notification SET status = ?, error_code = ?, last_error = ?,"
            " updated_at = ? WHERE status = ?",
            (
                STATUS_UNCERTAIN,
                "INTERRUPTED",
                "Отправка прервана перезапуском MES: результат неизвестен",
                clock.now_iso(),
                STATUS_SENDING,
            ),
        )
    count = int(cursor.rowcount or 0)
    if count and journal is not None:
        journal.tech(
            "warning",
            MODULE,
            "notify.recovered",
            "Незавершённые отправки переведены в неопределённый результат",
            {"count": count},
        )
    return count


def due_notifications(conn: sqlite3.Connection, now_iso: str, limit: int = 50) -> list[sqlite3.Row]:
    """Записи, готовые к внешней отправке: очередь и наступившее время повтора."""
    return fetch_all(
        conn,
        "SELECT * FROM notification WHERE status = ?"
        " AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
        " ORDER BY created_at, id LIMIT ?",
        (STATUS_QUEUED, now_iso, int(limit)),
    )


def next_attempt_at(conn: sqlite3.Connection) -> str | None:
    """Ближайшее запланированное время повтора (для одноразового пробуждения)."""
    row = fetch_one(
        conn,
        "SELECT min(next_attempt_at) AS moment FROM notification WHERE status = ?"
        " AND next_attempt_at IS NOT NULL",
        (STATUS_QUEUED,),
    )
    return None if row is None or row["moment"] is None else str(row["moment"])


def pending_count(conn: sqlite3.Connection) -> int:
    row = fetch_one(conn, "SELECT count(*) AS total FROM notification WHERE status = ?", (STATUS_QUEUED,))
    return int(row["total"]) if row else 0


# Состояние очереди → состояние доставки отчёта в tech_report (MES-D242).
REPORT_EMAIL_STATE: dict[str, str] = {
    STATUS_QUEUED: "queued",
    STATUS_SENDING: "queued",
    STATUS_SENT: "sent",
    STATUS_FAILED: "failed",
    STATUS_FALLBACK: "failed",
    STATUS_UNCERTAIN: "uncertain",
}


def _sync_report_state(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    status: str,
    *,
    now_iso: str,
    error_code: str | None = None,
    error_text: str | None = None,
) -> None:
    """Переносит результат ручной отправки отчёта в `tech_report` (MES-D242).

    Обновляется только отчёт, указанный в нагрузке записи очереди; остальные
    уведомления не затрагиваются. Текст ошибки безопасен: код и короткое
    сообщение канала без секретов и персональных данных.
    """
    if str(row["type"]) != TYPE_REPORT_EMAIL:
        return
    try:
        payload = json.loads(row["payload"])
        report_id = int(str(payload.get("report_id") or ""))
    except (TypeError, ValueError):
        return
    mapped = REPORT_EMAIL_STATE.get(str(status))
    if mapped is None:
        return
    error = None
    if mapped != "sent" and error_code:
        error = f"{error_code}: {error_text or ''}".strip()[:300]
    with transaction(conn):
        if mapped == "queued":
            conn.execute(
                "UPDATE tech_report SET email_status = ?, email_error = NULL WHERE id = ?",
                (mapped, report_id),
            )
        else:
            conn.execute(
                "UPDATE tech_report SET email_status = ?, email_at = ?, email_error = ?"
                " WHERE id = ?",
                (mapped, now_iso, error, report_id),
            )


def _retry_moment(now_iso: str) -> str:
    moment = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment + timedelta(minutes=RETRY_DELAY_MINUTES)).isoformat(timespec="seconds")


def _record(
    conn: sqlite3.Connection,
    notification_id: int,
    *,
    status: str,
    attempts: int,
    now_iso: str,
    result: str,
    error_code: str | None = None,
    last_error: str | None = None,
    next_attempt: str | None = None,
) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE notification SET status = ?, attempts = ?, last_attempt_at = ?,"
            " updated_at = ?, result = ?, error_code = ?, last_error = ?, next_attempt_at = ?"
            " WHERE id = ?",
            (
                status,
                attempts,
                now_iso,
                now_iso,
                result[:200],
                error_code,
                (last_error or "")[:300] or None,
                next_attempt,
                notification_id,
            ),
        )


def _apply_outcome(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    outcome: str,
    code: str,
    message: str,
    now_iso: str,
) -> str:
    """Применяет исход доставки к записи очереди и возвращает новое состояние."""
    attempts = int(row["attempts"]) + 1
    if outcome == "sent":
        _record(conn, int(row["id"]), status=STATUS_SENT, attempts=attempts, now_iso=now_iso,
                result=f"отправлено ({code})" if code else "отправлено")
        return STATUS_SENT
    if outcome == "uncertain":
        _record(conn, int(row["id"]), status=STATUS_UNCERTAIN, attempts=attempts, now_iso=now_iso,
                result="результат неизвестен", error_code=code, last_error=message)
        return STATUS_UNCERTAIN
    if outcome == "permanent":
        _record(conn, int(row["id"]), status=STATUS_FAILED, attempts=attempts, now_iso=now_iso,
                result="постоянная ошибка", error_code=code, last_error=message)
        return STATUS_FAILED
    if attempts < MAX_ATTEMPTS:
        _record(
            conn,
            int(row["id"]),
            status=STATUS_QUEUED,
            attempts=attempts,
            now_iso=now_iso,
            result="временная ошибка, назначен повтор",
            error_code=code,
            last_error=message,
            next_attempt=_retry_moment(now_iso),
        )
        return STATUS_QUEUED
    _record(conn, int(row["id"]), status=STATUS_FAILED, attempts=attempts, now_iso=now_iso,
            result="повторы исчерпаны", error_code=code, last_error=message)
    return STATUS_FAILED


def _mark_no_channel(conn: sqlite3.Connection, row: sqlite3.Row, now_iso: str, reason: str) -> str:
    """Канал выключен/не настроен: срочное событие остаётся во внутреннем резерве."""
    status = STATUS_FALLBACK if row["severity"] == URGENT else STATUS_FAILED
    _record(
        conn,
        int(row["id"]),
        status=status,
        attempts=int(row["attempts"]),
        now_iso=now_iso,
        result="внешняя отправка не выполнялась",
        error_code="CHANNEL_NOT_CONFIGURED",
        last_error=reason,
    )
    return status



def process_queue(
    conn: sqlite3.Connection,
    settings: Settings,
    journal: Journal,
    clock: Clock,
    *,
    adapters: dict[str, Any] | None = None,
    limit: int = 50,
) -> dict[str, int]:
    """Обрабатывает готовые к отправке записи. Сетевой сбой не ломает MES."""
    now_iso = clock.now_iso()
    if adapters is None:
        adapters = build_adapters(conn, settings)
    stats = {"processed": 0, "sent": 0, "retry": 0, "failed": 0, "uncertain": 0, "skipped": 0}
    for row in due_notifications(conn, now_iso, limit):
        stats["processed"] += 1
        channel = str(row["channel"])
        adapter = adapters.get(channel)
        if adapter is None:
            status = _mark_no_channel(conn, row, now_iso, "канал не настроен или отключён")
            _sync_report_state(
                conn, row, status, now_iso=now_iso,
                error_code="CHANNEL_NOT_CONFIGURED",
                error_text="канал не настроен или отключён",
            )
            stats["skipped"] += 1
            journal.tech(
                "warning",
                MODULE,
                "notify.channel_unavailable",
                "Канал недоступен, уведомление оставлено в MES",
                {"notification_id": int(row["id"]), "channel": channel, "status": status},
            )
            continue
        payload = json.loads(row["payload"])
        subject, text = _payload_text(payload)
        try:
            outcome = adapter.send(subject, text)
        except Exception:  # noqa: BLE001 — сбой адаптера не должен ломать очередь
            outcome = None
        if outcome is None:
            status = _apply_outcome(conn, row, "uncertain", "ADAPTER_ERROR",
                                    "Внутренняя ошибка адаптера канала", now_iso)
            _sync_report_state(
                conn, row, status, now_iso=now_iso,
                error_code="ADAPTER_ERROR",
                error_text="Внутренняя ошибка адаптера канала",
            )
            stats["uncertain"] += 1
            journal.tech("error", MODULE, "notify.adapter_error",
                         "Сбой адаптера канала",
                         {"notification_id": int(row["id"]), "channel": channel})
            continue
        status = _apply_outcome(conn, row, outcome.outcome, outcome.code, outcome.message, now_iso)
        _sync_report_state(
            conn, row, status, now_iso=now_iso,
            error_code=outcome.code or None,
            error_text=outcome.message or None,
        )
        bucket = {
            STATUS_SENT: "sent",
            STATUS_QUEUED: "retry",
            STATUS_FAILED: "failed",
            STATUS_UNCERTAIN: "uncertain",
        }.get(status, "failed")
        stats[bucket] += 1
        journal.tech(
            "info" if status == STATUS_SENT else "warning",
            MODULE,
            f"notify.{status}",
            "Результат внешней отправки",
            {"notification_id": int(row["id"]), "channel": channel,
             "attempt": int(row["attempts"]) + 1, "code": outcome.code or ""},
        )
    return stats


def retry_manual(conn: sqlite3.Connection, notification_id: int, clock: Clock) -> None:
    """Ручной повтор после подтверждения оператора (возможен дубль у получателя)."""
    row = fetch_one(conn, "SELECT * FROM notification WHERE id = ?", (int(notification_id),))
    if row is None:
        raise NotifyError("Уведомление не найдено")
    if row["status"] not in {STATUS_FAILED, STATUS_UNCERTAIN, STATUS_FALLBACK}:
        raise NotifyError("Повтор возможен только для ошибки, резерва или неопределённого результата")
    with transaction(conn):
        conn.execute(
            "UPDATE notification SET status = ?, attempts = 0, next_attempt_at = ?,"
            " updated_at = ?, result = ? WHERE id = ?",
            (STATUS_QUEUED, clock.now_iso(), clock.now_iso(), "ручной повтор подтверждён",
             int(notification_id)),
        )


def urgent_notifications(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT * FROM notification WHERE severity = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        (URGENT, int(limit)),
    )


def recent_notifications(conn: sqlite3.Connection, limit: int = 100) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT * FROM notification ORDER BY created_at DESC, id DESC LIMIT ?",
        (int(limit),),
    )


def queue_summary(conn: sqlite3.Connection) -> dict[str, int]:
    rows = fetch_all(conn, "SELECT status, count(*) AS total FROM notification GROUP BY status")
    summary = {status: 0 for status in STATE_LABELS}
    for row in rows:
        summary[str(row["status"])] = int(row["total"])
    summary["total"] = sum(summary[status] for status in STATE_LABELS)
    return summary


def open_attention_count(conn: sqlite3.Connection) -> int:
    """Сколько срочных событий требует решения оператора."""
    row = fetch_one(
        conn,
        "SELECT count(*) AS total FROM notification WHERE severity = ? AND status IN (?,?,?)",
        (URGENT, STATUS_FAILED, STATUS_UNCERTAIN, STATUS_FALLBACK),
    )
    return int(row["total"]) if row else 0
