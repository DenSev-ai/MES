"""Источники мониторинга, лимиты и недельная проверка (FR-07, MES-D212–MES-D226).

Сервис не хранит сырой HTML и текст страниц в журналах; в БД попадают только
очищенный адрес и статус проверки. Лимиты MES-D105 ведутся по бизнесу и неделе.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from ..adapters.web_fetch import FetchError, fetch_robots, fetch_text
from ..domain.market import (
    LIMIT_MINUTES,
    LIMIT_QUERIES,
    LIMIT_SOURCES,
    MAX_SNAPSHOTS_PER_SOURCE,
    MAX_SNAPSHOT_CHARS,
    SOURCE_STATUSES,
    analysis_task_text,
    change_summary,
    clean_url,
    content_hash,
    diff_paragraphs,
    domain_of,
    extract_links,
    extract_text,
    limit_state,
    mask_url,
    monthly_report_text,
    normalize_text,
    paragraphs,
    robots_allows,
    source_label,
    week_bounds,
    weekly_report_text,
)
from ..infra.clock import MSK
from ..infra.db import fetch_all, fetch_one, transaction
from ..domain.periods import month_bounds
from .ai import (
    AiBlockedPii,
    AiError,
    AiLimitReached,
    AiNeedsConfirmation,
    AiNotConfigured,
    generate_material_text,
)

DISCOVERY_LIMIT_PER_RUN = 5
TRANSITIONS: dict[str, set[str]] = {
    "suggested": {"active", "rejected"},
    "active": {"paused", "rejected"},
    "paused": {"active", "rejected"},
    "rejected": {"active"},
}


class MarketError(ValueError):
    """Ошибка работы с источниками и проверкой."""


def _business(conn: sqlite3.Connection, business_id: int) -> None:
    if fetch_one(conn, "SELECT id FROM business WHERE id = ?", (int(business_id),)) is None:
        raise PermissionError("Бизнес недоступен для текущего профиля")


def _business_row(conn: sqlite3.Connection, business_id: int) -> sqlite3.Row:
    row = fetch_one(conn, "SELECT id, name FROM business WHERE id = ?", (int(business_id),))
    if row is None:
        raise PermissionError("Бизнес недоступен для текущего профиля")
    return row


def save_snapshot(
    conn: sqlite3.Connection,
    business_id: int,
    source_id: int,
    url: str,
    html: str,
    now_iso: str,
) -> dict[str, Any]:
    """Сохраняет снимок страницы и определяет существенное изменение (MES-D214, MES-D215).

    Хранятся очищенный текст и хэш, не более четырёх последних снимков на источник.
    Наблюдение создаётся только для первого снимка и существенного изменения.
    """
    text = normalize_text(extract_text(html))[:MAX_SNAPSHOT_CHARS]
    digest = content_hash(text)
    previous = fetch_one(
        conn,
        "SELECT id, content_hash, clean_text FROM market_snapshot"
        " WHERE business_id = ? AND source_id = ?"
        " ORDER BY fetched_at DESC, id DESC LIMIT 1",
        (int(business_id), int(source_id)),
    )
    change_kind = "new"
    diff: dict[str, object] | None = None
    if previous is not None:
        if str(previous["content_hash"]) == digest:
            change_kind = "unchanged"
        else:
            diff = diff_paragraphs(
                paragraphs(str(previous["clean_text"] or "")), paragraphs(text)
            )
            change_kind = "changed" if diff["significant"] else "unchanged"
    summary = (
        "Первое сохранение страницы"
        if change_kind == "new"
        else (change_summary(diff) if diff is not None else "Существенных изменений нет")
    )
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO market_snapshot (business_id, source_id, url_clean, fetched_at,"
            " http_status, content_hash, clean_text, text_length, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (int(business_id), int(source_id), url, now_iso, 200, digest, text,
             len(text), now_iso),
        )
        snapshot_id = int(cursor.lastrowid)
        conn.execute(
            "DELETE FROM market_snapshot WHERE source_id = ? AND id NOT IN"
            " (SELECT id FROM market_snapshot WHERE source_id = ?"
            "  ORDER BY fetched_at DESC, id DESC LIMIT ?)",
            (int(source_id), int(source_id), MAX_SNAPSHOTS_PER_SOURCE),
        )
    observation_id = None
    if change_kind in ("new", "changed"):
        with transaction(conn):
            observation = conn.execute(
                "INSERT INTO market_observation (business_id, source_url, retrieved_at, kind,"
                " description, significance, conclusion, created_at, source_id, change_kind)"
                " VALUES (?,?,?, 'competitor', ?, NULL, NULL, ?, ?, ?)",
                (int(business_id), url, now_iso, summary, now_iso, int(source_id), change_kind),
            )
            observation_id = int(observation.lastrowid)
    return {
        "snapshot_id": snapshot_id,
        "change_kind": change_kind,
        "summary": summary,
        "text_length": len(text),
        "previous_id": None if previous is None else int(previous["id"]),
        "observation_id": observation_id,
    }


MARKET_TEMPLATE_FALLBACK = (
    "Ты аналитик рынка детского дополнительного образования.\n"
    "Правила:\n"
    "- опирайся только на перечисленные подтверждённые изменения;\n"
    "- не выдумывай факты, цены и обещания;\n"
    "- не используй персональные данные;\n"
    "- дай не более трёх коротких выводов для маркетинговых решений.\n"
    "Задание:\n"
    "{task}"
)


def _market_template(settings) -> str:
    templates_dir = getattr(settings, "templates_dir", None)
    if templates_dir is None:
        return MARKET_TEMPLATE_FALLBACK
    path = templates_dir / "prompts" / "market_v1.txt"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return MARKET_TEMPLATE_FALLBACK


def _ai_conclusion(
    conn: sqlite3.Connection, settings, business_id: int, observations: list[dict[str, Any]],
    now_iso: str, transport=None,
) -> tuple[str | None, str]:
    """Вывод ИИ только по коротким сводкам наблюдений (MES-D221)."""
    if settings is None:
        return None, ""
    rows = [f"{item['label']}: {item['summary']}" for item in observations][:10]
    if not rows:
        return None, ""
    try:
        result = generate_material_text(
            conn, settings, business_id,
            task=analysis_task_text(rows),
            purpose="market",
            now_iso=now_iso,
            transport=transport,
            template_text=_market_template(settings),
        )
    except AiBlockedPii:
        return None, "Передача во внешний ИИ остановлена проверкой персональных данных: нужна проверка оператором."
    except AiNeedsConfirmation:
        return None, "Требуется подтверждение передачи данных: выводы не сформированы."
    except AiLimitReached as exc:
        return None, f"Лимит ИИ: {exc}. Выводы не сформированы."
    except AiNotConfigured:
        return None, "ИИ не настроен: выводы не сформированы, нужна проверка оператором."
    except AiError as exc:
        return None, f"ИИ недоступен: {exc}. Выводы не сформированы."
    return (result.text.strip() or None), ""


def _observation_rows(
    conn: sqlite3.Connection, business_id: int, period_start: str, period_end: str
) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT o.id, o.source_id, o.source_url, o.retrieved_at, o.description,"
        " o.significance, o.change_kind, COALESCE(s.label, o.source_url) AS label"
        " FROM market_observation o LEFT JOIN market_source s ON s.id = o.source_id"
        " WHERE o.business_id = ? AND o.retrieved_at >= ? AND o.retrieved_at <= ?"
        " ORDER BY o.retrieved_at DESC, o.id DESC",
        (int(business_id), period_start, period_end + "T23:59:59"),
    )


SOURCE_SELECT = (
    "SELECT id, business_id, url, url_clean, domain, label, status, origin, approved_at,"
    " last_checked_at, last_status, last_error, created_at FROM market_source"
)


def list_sources(
    conn: sqlite3.Connection, business_id: int, *, statuses: tuple[str, ...] | None = None
) -> list[sqlite3.Row]:
    _business(conn, business_id)
    if statuses:
        placeholders = ",".join("?" * len(statuses))
        return fetch_all(
            conn,
            SOURCE_SELECT + f" WHERE business_id = ? AND status IN ({placeholders})"
            " ORDER BY status, domain, id",
            (int(business_id), *statuses),
        )
    return fetch_all(
        conn, SOURCE_SELECT + " WHERE business_id = ? ORDER BY status, domain, id",
        (int(business_id),),
    )


def get_source(conn: sqlite3.Connection, business_id: int, source_id: int) -> sqlite3.Row:
    row = fetch_one(
        conn, SOURCE_SELECT + " WHERE id = ? AND business_id = ?",
        (int(source_id), int(business_id)),
    )
    if row is None:
        raise MarketError("Источник не найден в текущем бизнесе")
    return row


def add_source(
    conn: sqlite3.Connection,
    business_id: int,
    url: str,
    *,
    origin: str = "operator",
    label: str | None = None,
    now_iso: str,
) -> int:
    """Добавляет источник: оператор — сразу активный, найденный — предложение."""
    _business(conn, business_id)
    if origin not in ("operator", "discovery"):
        raise MarketError("Недопустимое происхождение источника")
    cleaned = clean_url(url)
    if fetch_one(
        conn,
        "SELECT id FROM market_source WHERE business_id = ? AND url_clean = ?",
        (int(business_id), cleaned),
    ) is not None:
        raise MarketError("Такой источник уже добавлен")
    status = "active" if origin == "operator" else "suggested"
    approved_at = now_iso if status == "active" else None
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO market_source (business_id, url, url_clean, domain, label, status,"
            " origin, approved_at, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (int(business_id), url.strip(), cleaned, domain_of(cleaned),
             (label or source_label(cleaned))[:120], status, origin, approved_at, now_iso),
        )
    return int(cursor.lastrowid)


def set_status(
    conn: sqlite3.Connection, business_id: int, source_id: int, status: str, now_iso: str
) -> sqlite3.Row:
    """Меняет статус источника по разрешённым переходам (MES-D213)."""
    if status not in SOURCE_STATUSES:
        raise MarketError("Недопустимый статус источника")
    current = get_source(conn, business_id, source_id)
    if status == current["status"]:
        return current
    if status not in TRANSITIONS.get(str(current["status"]), set()):
        raise MarketError("Недопустимый переход статуса источника")
    approved_at = now_iso if status == "active" else current["approved_at"]
    with transaction(conn):
        conn.execute(
            "UPDATE market_source SET status = ?, approved_at = ? WHERE id = ? AND business_id = ?",
            (status, approved_at, int(source_id), int(business_id)),
        )
    return get_source(conn, business_id, source_id)


def delete_source(conn: sqlite3.Connection, business_id: int, source_id: int) -> None:
    """Удаляет источник и его снимки (каскад по внешнему ключу)."""
    get_source(conn, business_id, source_id)
    with transaction(conn):
        conn.execute(
            "DELETE FROM market_source WHERE id = ? AND business_id = ?",
            (int(source_id), int(business_id)),
        )


def week_key(now_iso: str) -> str:
    """Начало недели мониторинга по Москве (MES-D218)."""
    moment = datetime.fromisoformat(str(now_iso).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=MSK)
    monday, _ = week_bounds(moment.astimezone(MSK).date())
    return monday.isoformat()


def usage(conn: sqlite3.Connection, business_id: int, now_iso: str) -> dict[str, int]:
    week = week_key(now_iso)
    row = fetch_one(
        conn,
        "SELECT sources_used, queries_used, minutes_used FROM research_usage"
        " WHERE business_id = ? AND week_start = ?",
        (int(business_id), week),
    )
    return {
        "week": week,
        "sources": 0 if row is None else int(row["sources_used"]),
        "queries": 0 if row is None else int(row["queries_used"]),
        "minutes": 0 if row is None else int(row["minutes_used"]),
    }


def _add_usage(
    conn: sqlite3.Connection, business_id: int, week: str, *,
    sources: int = 0, queries: int = 0, minutes: int = 0,
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO research_usage (business_id, week_start, sources_used, queries_used,"
            " minutes_used) VALUES (?,?,?,?,?)"
            " ON CONFLICT(business_id, week_start) DO UPDATE SET"
            " sources_used = sources_used + excluded.sources_used,"
            " queries_used = queries_used + excluded.queries_used,"
            " minutes_used = minutes_used + excluded.minutes_used",
            (int(business_id), week, int(sources), int(queries), int(minutes)),
        )


def limits(conn: sqlite3.Connection, business_id: int, now_iso: str) -> dict[str, Any]:
    """Остаток лимитов и пороги 80/100 процентов для экрана и отчётов."""
    used = usage(conn, business_id, now_iso)
    state = limit_state(used["sources"], used["queries"], used["minutes"])
    return {
        "week": used["week"],
        **state,
        "limits": {
            "sources": LIMIT_SOURCES,
            "queries": LIMIT_QUERIES,
            "minutes": LIMIT_MINUTES,
        },
    }


def suggest_sources_from_html(
    conn: sqlite3.Connection,
    business_id: int,
    page_url: str,
    html: str,
    now_iso: str,
    *,
    limit: int = DISCOVERY_LIMIT_PER_RUN,
) -> int:
    """Добавляет найденные ссылки как предложения источников (MES-D213, MES-D226)."""
    if limit <= 0:
        return 0
    existing = {
        str(row["url_clean"])
        for row in fetch_all(
            conn, "SELECT url_clean FROM market_source WHERE business_id = ?", (int(business_id),)
        )
    }
    added = 0
    with transaction(conn):
        for link in extract_links(html, page_url):
            if link in existing:
                continue
            cursor = conn.execute(
                "INSERT OR IGNORE INTO market_source (business_id, url, url_clean, domain, label,"
                " status, origin, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (int(business_id), link, link, domain_of(link), source_label(link),
                 "suggested", "discovery", now_iso),
            )
            if cursor.rowcount:
                existing.add(link)
                added += 1
            if added >= limit:
                break
    return added


def _mark_source(
    conn: sqlite3.Connection,
    business_id: int,
    source_id: int,
    status: str,
    error: str | None,
    now_iso: str,
) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE market_source SET last_checked_at = ?, last_status = ?, last_error = ?"
            " WHERE id = ? AND business_id = ?",
            (now_iso, status, error, int(source_id), int(business_id)),
        )


def run_weekly(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    now_iso: str,
    journal=None,
    transport=None,
    minutes: int | None = None,
    discovery: bool = True,
) -> dict[str, Any]:
    """Проверяет активные источники в пределах лимитов MES-D105 (MES-D212–MES-D220).

    Повтор выполняется один раз и только для временной ошибки; каждая сетевая
    попытка учитывается в счётчике запросов. Текст страниц в журнал не пишется.
    """
    _business(conn, business_id)
    week = week_key(now_iso)
    used = usage(conn, business_id, now_iso)
    state = limit_state(used["sources"], used["queries"], used["minutes"])
    result: dict[str, Any] = {
        "business_id": int(business_id),
        "week": week,
        "checked": 0,
        "ok": 0,
        "unavailable": 0,
        "blocked": 0,
        "suggested": 0,
        "changes": 0,
        "stopped": False,
        "stop_reason": "",
        "limits": state,
    }
    if state["stop"]:
        result["stopped"] = True
        result["stop_reason"] = str(state["stop_reason"])
        if journal is not None:
            journal.tech(
                "info", "MOD-MARKET", "market.limit_reached",
                "Лимит мониторинга уже достигнут",
                {"business_id": int(business_id), "reason": state["stop_reason"]},
            )
        return result

    remaining = max(LIMIT_SOURCES - used["sources"], 0)
    sources = fetch_all(
        conn,
        SOURCE_SELECT + " WHERE business_id = ? AND status = 'active'"
        " ORDER BY last_checked_at IS NOT NULL, last_checked_at, id LIMIT ?",
        (int(business_id), remaining),
    )
    queries = 0
    pages: list[tuple[str, str]] = []
    started = time.monotonic()
    for source in sources:
        url = str(source["url_clean"])
        path = urlsplit(url).path or "/"
        try:
            robots = fetch_robots(url, transport=transport)
            queries += 1
        except FetchError as exc:
            _mark_source(conn, business_id, int(source["id"]), "unavailable",
                         f"robots_{exc.code}", now_iso)
            result["checked"] += 1
            result["unavailable"] += 1
            continue
        if robots is not None and not robots_allows(path, robots):
            _mark_source(conn, business_id, int(source["id"]), "blocked",
                         "robots_disallow", now_iso)
            result["checked"] += 1
            result["blocked"] += 1
            continue
        page = None
        error: FetchError | None = None
        for _attempt in range(2):
            try:
                page = fetch_text(url, transport=transport)
                queries += 1
                break
            except FetchError as exc:
                queries += 1
                error = exc
                if not exc.transient:
                    break
        result["checked"] += 1
        if page is None:
            _mark_source(conn, business_id, int(source["id"]), "unavailable",
                         error.code if error is not None else "error", now_iso)
            result["unavailable"] += 1
            continue
        _mark_source(conn, business_id, int(source["id"]), "ok", None, now_iso)
        result["ok"] += 1
        pages.append((url, page.text))
        snapshot = save_snapshot(
            conn, business_id, int(source["id"]), url, page.text, now_iso
        )
        if snapshot["change_kind"] == "changed":
            result["changes"] += 1

    if discovery and pages:
        budget = DISCOVERY_LIMIT_PER_RUN
        for page_url, html in pages:
            added = suggest_sources_from_html(
                conn, business_id, page_url, html, now_iso, limit=budget
            )
            result["suggested"] += added
            budget -= added
            if budget <= 0:
                break

    if minutes is None:
        elapsed = time.monotonic() - started
        spent = int(elapsed // 60) + (1 if elapsed % 60 else 0) if result["checked"] else 0
    else:
        spent = int(minutes)
    if result["checked"] or queries or spent:
        _add_usage(conn, business_id, week, sources=result["checked"],
                   queries=queries, minutes=spent)
    new_state = limit_state(
        used["sources"] + result["checked"],
        used["queries"] + queries,
        used["minutes"] + spent,
    )
    result["limits"] = new_state
    if new_state["stop"]:
        result["stopped"] = True
        result["stop_reason"] = str(new_state["stop_reason"])
    if journal is not None:
        journal.tech(
            "info", "MOD-MARKET", "market.checked",
            "Проверка источников выполнена",
            {
                "business_id": int(business_id),
                "checked": result["checked"],
                "ok": result["ok"],
                "unavailable": result["unavailable"],
                "blocked": result["blocked"],
                "suggested": result["suggested"],
                "changes": result["changes"],
                "stopped": result["stopped"],
            },
        )
        if new_state["warn"]:
            journal.tech(
                "info", "MOD-MARKET", "market.limit_warning",
                "Достигнут порог лимита мониторинга",
                {"business_id": int(business_id), "percent": new_state["percent"]},
            )
    return result


def run_market_weekly(
    conn: sqlite3.Connection, clock, journal, *, catch_up: bool = False,
    transport=None, settings=None,
) -> list[int]:
    """Недельная проверка и отчёт по всем бизнесам с активными источниками (MES-D219)."""
    rows = fetch_all(
        conn, "SELECT DISTINCT business_id FROM market_source WHERE status = 'active'"
              " ORDER BY business_id"
    )
    executed: list[int] = []
    today = date.fromisoformat(clock.today_iso())
    monday, sunday = week_bounds(today)
    for row in rows:
        business_id = int(row["business_id"])
        run_weekly(conn, business_id, now_iso=clock.now_iso(), journal=journal,
                   transport=transport)
        ensure_weekly_report(
            conn, business_id,
            period_start=monday.isoformat(), period_end=sunday.isoformat(),
            now_iso=clock.now_iso(), catch_up=catch_up, settings=settings,
            transport=transport, journal=journal,
        )
        executed.append(business_id)
    if executed:
        journal.tech(
            "info", "MOD-MARKET", "market.run",
            "Недельная проверка источников завершена",
            {"businesses": len(executed), "catch_up": bool(catch_up)},
        )
    return executed


def _unavailable_sources(conn: sqlite3.Connection, business_id: int) -> list[dict[str, str]]:
    rows = fetch_all(
        conn,
        SOURCE_SELECT + " WHERE business_id = ? AND last_status IN ('unavailable','blocked')"
        " ORDER BY domain, id",
        (int(business_id),),
    )
    return [
        {"label": str(row["label"]), "reason": str(row["last_error"] or "нет ответа")}
        for row in rows
    ]


def _save_report(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    kind: str,
    period_start: str,
    period_end: str,
    now_iso: str,
    status: str,
    body: str,
    catch_up: bool,
    notes: str,
) -> int:
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO market_report (business_id, kind, period_start, period_end,"
            " generated_at, file_path, status, body, catch_up, notes)"
            " VALUES (?,?,?,?,?, NULL, ?,?,?,?)",
            (int(business_id), kind, period_start, period_end, now_iso, status, body,
             1 if catch_up else 0, notes[:500]),
        )
    return int(cursor.lastrowid)


def build_weekly_report(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    period_start: str,
    period_end: str,
    now_iso: str,
    catch_up: bool = False,
    settings=None,
    transport=None,
    journal=None,
) -> int:
    """Формирует и сохраняет недельный отчёт конкурентов (MES-D216)."""
    business = _business_row(conn, business_id)
    rows = _observation_rows(conn, business_id, period_start, period_end)
    changes = [
        {
            "label": str(row["label"]),
            "summary": str(row["description"]),
            "significance": row["significance"],
            "url": str(row["source_url"]),
        }
        for row in rows
    ]
    observed = {int(row["source_id"]) for row in rows if row["source_id"] is not None}
    active = fetch_all(
        conn,
        SOURCE_SELECT + " WHERE business_id = ? AND status = 'active' ORDER BY domain, id",
        (int(business_id),),
    )
    unchanged = [
        str(row["label"]) for row in active
        if row["last_status"] == "ok" and int(row["id"]) not in observed
    ]
    unavailable = _unavailable_sources(conn, business_id)
    state = limits(conn, business_id, now_iso)
    status = "partial" if state["stop"] or unavailable else "complete"
    conclusion, note = _ai_conclusion(conn, settings, business_id, changes, now_iso, transport)
    body = weekly_report_text(
        business_name=str(business["name"]),
        period_start=period_start,
        period_end=period_end,
        generated_at=now_iso,
        catch_up=catch_up,
        changes=changes,
        unchanged=unchanged,
        unavailable=unavailable,
        limits=state,
        conclusion=conclusion or (note or None),
    )
    notes = "; ".join(filter(None, [note, *[f"{u['label']}: {u['reason']}" for u in unavailable]]))
    report_id = _save_report(
        conn, business_id, kind="weekly", period_start=period_start, period_end=period_end,
        now_iso=now_iso, status=status, body=body, catch_up=catch_up, notes=notes,
    )
    if journal is not None:
        journal.tech(
            "info", "MOD-MARKET", "market.report_ready",
            "Сформирован недельный отчёт мониторинга",
            {"business_id": int(business_id), "report_id": report_id, "status": status,
             "catch_up": bool(catch_up)},
        )
    return report_id


def find_report(
    conn: sqlite3.Connection, business_id: int, *, kind: str, period_start: str
) -> sqlite3.Row | None:
    """Возвращает существующий отчёт за период или None (без создания нового)."""
    return fetch_one(
        conn,
        REPORT_SELECT + " WHERE business_id = ? AND kind = ? AND period_start = ?"
        " ORDER BY id LIMIT 1",
        (int(business_id), kind, period_start),
    )


def ensure_weekly_report(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    period_start: str,
    period_end: str,
    now_iso: str,
    catch_up: bool = False,
    settings=None,
    transport=None,
    journal=None,
) -> tuple[int, bool]:
    """Недельный отчёт за период: существующий возвращается без дубля.

    Возвращает идентификатор отчёта и признак создания нового. Старые отчёты
    не удаляются, месячная защита от дублей не затрагивается.
    """
    existing = find_report(conn, business_id, kind="weekly", period_start=period_start)
    if existing is not None:
        if journal is not None:
            journal.tech(
                "info", "MOD-MARKET", "market.report_exists",
                "Недельный отчёт за период уже существует",
                {"business_id": int(business_id), "report_id": int(existing["id"])},
            )
        return int(existing["id"]), False
    report_id = build_weekly_report(
        conn, business_id,
        period_start=period_start, period_end=period_end, now_iso=now_iso,
        catch_up=catch_up, settings=settings, transport=transport, journal=journal,
    )
    return report_id, True


def build_monthly_report(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    period_start: str,
    period_end: str,
    now_iso: str,
    catch_up: bool = False,
    missing_months: int = 0,
    settings=None,
    transport=None,
    journal=None,
) -> int:
    """Формирует и сохраняет месячный обзор рынка (MES-D217)."""
    business = _business_row(conn, business_id)
    catch_up = catch_up or missing_months > 0
    rows = _observation_rows(conn, business_id, period_start, period_end)
    items = [
        {"label": str(row["label"]), "summary": str(row["description"])}
        for row in rows
    ]
    groups = [{"title": "Конкуренты", "items": items}] if items else []
    unavailable = _unavailable_sources(conn, business_id)
    state = limits(conn, business_id, now_iso)
    status = "partial" if state["stop"] or unavailable else "complete"
    ai_rows = [
        {"label": str(row["label"]), "summary": str(row["description"])}
        for row in rows
    ]
    conclusion, note = _ai_conclusion(conn, settings, business_id, ai_rows, now_iso, transport)
    gaps_note = f"пропущено месяцев: {missing_months}" if missing_months else ""
    body = monthly_report_text(
        business_name=str(business["name"]),
        period_start=period_start,
        period_end=period_end,
        generated_at=now_iso,
        catch_up=catch_up,
        groups=groups,
        unavailable=unavailable,
        limits=state,
        conclusion=conclusion or (note or None),
        gaps_note=gaps_note,
    )
    notes = "; ".join(filter(None, [note, gaps_note,
                                    *[f"{u['label']}: {u['reason']}" for u in unavailable]]))
    report_id = _save_report(
        conn, business_id, kind="monthly", period_start=period_start, period_end=period_end,
        now_iso=now_iso, status=status, body=body, catch_up=catch_up, notes=notes,
    )
    if journal is not None:
        journal.tech(
            "info", "MOD-MARKET", "market.report_ready",
            "Сформирован месячный обзор рынка",
            {"business_id": int(business_id), "report_id": report_id, "status": status,
             "catch_up": bool(catch_up)},
        )
    return report_id


REPORT_SELECT = (
    "SELECT id, business_id, kind, period_start, period_end, generated_at, file_path,"
    " status, catch_up, notes, body, reviewed_at FROM market_report"
)


def list_reports(
    conn: sqlite3.Connection, business_id: int, *, kind: str | None = None, limit: int = 20
) -> list[sqlite3.Row]:
    _business(conn, business_id)
    if kind:
        return fetch_all(
            conn,
            REPORT_SELECT + " WHERE business_id = ? AND kind = ?"
            " ORDER BY period_start DESC, id DESC LIMIT ?",
            (int(business_id), kind, int(limit)),
        )
    return fetch_all(
        conn,
        REPORT_SELECT + " WHERE business_id = ? ORDER BY period_start DESC, id DESC LIMIT ?",
        (int(business_id), int(limit)),
    )


def get_report(conn: sqlite3.Connection, business_id: int, report_id: int) -> sqlite3.Row:
    row = fetch_one(
        conn, REPORT_SELECT + " WHERE id = ? AND business_id = ?",
        (int(report_id), int(business_id)),
    )
    if row is None:
        raise MarketError("Отчёт не найден в текущем бизнесе")
    return row


def mark_report_reviewed(
    conn: sqlite3.Connection, business_id: int, report_id: int, now_iso: str
) -> sqlite3.Row:
    """Отмечает отчёт проверенным оператором (MES-D224, MES-D227)."""
    get_report(conn, business_id, report_id)
    with transaction(conn):
        conn.execute(
            "UPDATE market_report SET reviewed_at = ? WHERE id = ? AND business_id = ?",
            (now_iso, int(report_id), int(business_id)),
        )
    return get_report(conn, business_id, report_id)


def _months_between(start_iso: str, end_iso: str) -> int:
    start = date.fromisoformat(start_iso[:10])
    end = date.fromisoformat(end_iso[:10])
    return (end.year - start.year) * 12 + (end.month - start.month)


def run_market_monthly(
    conn: sqlite3.Connection, clock, journal, *, catch_up: bool = False,
    settings=None, transport=None,
) -> list[int]:
    """Месячный обзор рынка: один отчёт на месяц, пропуски отмечаются (MES-D219)."""
    rows = fetch_all(
        conn, "SELECT DISTINCT business_id FROM market_source WHERE status = 'active'"
              " ORDER BY business_id"
    )
    today = date.fromisoformat(clock.today_iso())
    period_start, period_end = month_bounds(today)
    executed: list[int] = []
    for row in rows:
        business_id = int(row["business_id"])
        exists = fetch_one(
            conn,
            "SELECT 1 FROM market_report WHERE business_id = ? AND kind = 'monthly'"
            " AND period_start = ?",
            (business_id, period_start),
        )
        if exists is not None:
            continue
        last = fetch_one(
            conn,
            "SELECT period_start FROM market_report WHERE business_id = ? AND kind = 'monthly'"
            " ORDER BY period_start DESC LIMIT 1",
            (business_id,),
        )
        missing = 0
        if last is not None:
            missing = max(_months_between(str(last["period_start"]), period_start) - 1, 0)
        build_monthly_report(
            conn, business_id,
            period_start=period_start, period_end=period_end,
            now_iso=clock.now_iso(), catch_up=catch_up or missing > 0,
            missing_months=missing, settings=settings, transport=transport, journal=journal,
        )
        executed.append(business_id)
    if executed:
        journal.tech(
            "info", "MOD-MARKET", "market.monthly_ready",
            "Месячный обзор рынка сформирован",
            {"businesses": len(executed), "catch_up": bool(catch_up)},
        )
    return executed
