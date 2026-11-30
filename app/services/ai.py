"""Учёт ИИ-операций, лимита 3 $/мес и вызовов OpenRouter (FR-11, MES-D099, MES-D132).

Ключ читается только из защищённого хранилища DPAPI (MES-D102); `.env`
принимается как разовый источник импорта. Текст запроса и ответ модели не
сохраняются (MES-D194), подтверждение оператора не журналируется (MES-D183).
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass

from ..adapters.ai_openrouter import AiTransportError, generate
from ..config import Settings
from ..domain.ai import (
    PROMPT_VERSION,
    STATUS_PII,
    BudgetState,
    ScanResult,
    anonymize,
    budget_state,
    build_prompt,
    scan,
)
from ..infra.db import fetch_one, transaction
from ..infra.secrets import SecretStore
from pathlib import Path

KEY_NAME = "openrouter_api_key"


class AiError(ValueError):
    code = "AI_ERROR"


class AiNotConfigured(AiError):
    code = "AI_NOT_CONFIGURED"


class AiBlockedPii(AiError):
    code = "AI_PII_BLOCKED"

    def __init__(self, result: ScanResult) -> None:
        super().__init__(
            "Передача во внешний ИИ остановлена: в задании обнаружены "
            "персональные данные (MES-D181, MES-D184)."
        )
        self.result = result


class AiNeedsConfirmation(AiError):
    code = "AI_PII_UNCERTAIN"

    def __init__(self, result: ScanResult) -> None:
        super().__init__(
            "Не удалось уверенно проверить задание: передача остановлена до решения "
            "оператора (MES-D181)."
        )
        self.result = result


class AiLimitReached(AiError):
    code = "AI_LIMIT_REACHED"


@dataclass(frozen=True)
class GenerationResult:
    text: str
    model: str
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: float | None
    budget: BudgetState


def api_key(store: SecretStore) -> str | None:
    return store.get(KEY_NAME) or None


def month_of(now_iso: str) -> str:
    return (now_iso or "")[:7]


def spent_usd(conn: sqlite3.Connection, business_id: int, now_iso: str) -> float:
    row = fetch_one(
        conn,
        "SELECT spent_usd FROM ai_budget_usage WHERE business_id = ? AND month = ?",
        (business_id, month_of(now_iso)),
    )
    return float(row["spent_usd"]) if row is not None else 0.0


def current_budget(
    conn: sqlite3.Connection, settings: Settings, business_id: int, now_iso: str
) -> BudgetState:
    return budget_state(
        spent_usd(conn, business_id, now_iso), settings.ai_monthly_limit_usd
    )


def _record(
    conn: sqlite3.Connection,
    *,
    business_id: int,
    model: str,
    purpose: str,
    started_at: str,
    finished_at: str | None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    cost_usd: float | None = None,
    status: str,
    error_code: str | None = None,
) -> int:
    """Запись об операции без текста запроса и ответа (MES-D194)."""
    cursor = conn.execute(
        "INSERT INTO ai_operation (business_id, role, model, prompt_version, purpose,"
        " started_at, finished_at, tokens_in, tokens_out, cost_usd, result_status,"
        " error_code) VALUES (?, 'generation', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            business_id,
            model,
            PROMPT_VERSION,
            purpose,
            started_at,
            finished_at,
            tokens_in,
            tokens_out,
            cost_usd,
            status,
            error_code,
        ),
    )
    return int(cursor.lastrowid)


def _add_spend(
    conn: sqlite3.Connection, business_id: int, month: str, cost_usd: float | None
) -> None:
    if cost_usd is None or cost_usd <= 0:
        return
    conn.execute(
        "INSERT INTO ai_budget_usage (business_id, month, spent_usd) VALUES (?,?,?)"
        " ON CONFLICT(business_id, month) DO UPDATE SET spent_usd = spent_usd + excluded.spent_usd",
        (business_id, month, float(cost_usd)),
    )


def _dotenv_value(path, name: str) -> str | None:
    """Значение из простого `.env` (KEY=VALUE, комментарии через #)."""
    try:
        content = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == name:
            cleaned = value.strip().strip('"').strip("'")
            return cleaned or None
    return None


def ensure_key_import(settings: Settings, env_path=None) -> bool:
    """Импорт ключа из окружения или `.env` в DPAPI-хранилище (MES-D102, MES-D200).

    Импорт выполняется один раз: если ключ уже есть в `secrets.bin`, файл
    окружения не читается и не перезаписывает сохранённое значение.
    """
    store = SecretStore(settings.secrets_path)
    if store.get(KEY_NAME):
        return False
    value = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if not value:
        candidate = Path(env_path) if env_path is not None else settings.base_dir / ".env"
        value = _dotenv_value(candidate, "OPENROUTER_API_KEY") or ""
    if not value:
        return False
    store.set(KEY_NAME, value)
    return True


def _prompt_template(settings: Settings) -> str | None:
    """Шаблон задания из `app/templates/prompts` с версией (ARCHITECTURE §9)."""
    path = settings.templates_dir / "prompts" / f"{PROMPT_VERSION}.txt"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def generate_material_text(
    conn: sqlite3.Connection,
    settings: Settings,
    business_id: int,
    *,
    task: str,
    now_iso: str,
    purpose: str = "material",
    confirm: bool = False,
    transport=None,
    template_text: str | None = None,
) -> GenerationResult:
    """Готовит текст через OpenRouter: обезличивание, проверка ПД, лимит, вызов.

    `confirm` — разовое разрешение оператора для одного вызова (MES-D182):
    оно не сохраняется и не журналируется (MES-D183).
    """
    key = api_key(SecretStore(settings.secrets_path))
    if not key:
        raise AiNotConfigured(
            "Ключ OpenRouter не задан: впишите OPENROUTER_API_KEY в .env — MES "
            "импортирует его в защищённое хранилище (MES-D102)."
        )
    checked = scan(task)
    if checked.blocked and not confirm:
        if checked.status == STATUS_PII:
            _record(
                conn, business_id=business_id, model=settings.ai_model, purpose=purpose,
                started_at=now_iso, finished_at=now_iso, status="blocked_pii",
                error_code="pii_found",
            )
            raise AiBlockedPii(checked)
        raise AiNeedsConfirmation(checked)

    budget = current_budget(conn, settings, business_id, now_iso)
    if not budget.allowed:
        _record(
            conn, business_id=business_id, model=settings.ai_model, purpose=purpose,
            started_at=now_iso, finished_at=now_iso, status="limit", error_code="month_limit",
        )
        raise AiLimitReached(budget.reason)

    prompt = build_prompt(
        anonymize(task),
        template_text if template_text is not None else _prompt_template(settings),
    )
    try:
        result = generate(
            api_key=key,
            model=settings.ai_model,
            prompt=prompt,
            base_url=settings.ai_base_url,
            transport=transport,
        )
    except AiTransportError as exc:
        status = "limit" if exc.code == "provider_403" else "error"
        _record(
            conn, business_id=business_id, model=settings.ai_model, purpose=purpose,
            started_at=now_iso, finished_at=now_iso, status=status, error_code=exc.code,
        )
        failure = AiError(str(exc))
        failure.code = f"AI_{exc.code.upper()}"
        raise failure from exc

    with transaction(conn):
        _record(
            conn, business_id=business_id, model=result.model, purpose=purpose,
            started_at=now_iso, finished_at=now_iso, tokens_in=result.tokens_in,
            tokens_out=result.tokens_out, cost_usd=result.cost_usd, status="ok",
        )
        _add_spend(conn, business_id, month_of(now_iso), result.cost_usd)
    return GenerationResult(
        text=result.text,
        model=result.model,
        tokens_in=result.tokens_in,
        tokens_out=result.tokens_out,
        cost_usd=result.cost_usd,
        budget=current_budget(conn, settings, business_id, now_iso),
    )

