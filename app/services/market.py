"""Источники мониторинга, лимиты и недельная проверка (FR-07, MES-D212–MES-D226).

Сервис не хранит сырой HTML и текст страниц в журналах; в БД попадают только
очищенный адрес и статус проверки. Лимиты MES-D105 ведутся по бизнесу и неделе.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from ..adapters.web_fetch import FetchError, fetch_robots, fetch_text
from ..domain.market import (
    LIMIT_MINUTES,
    LIMIT_QUERIES,
    LIMIT_SOURCES,
    SOURCE_STATUSES,
    clean_url,
    domain_of,
    extract_links,
    limit_state,
    mask_url,
    robots_allows,
    source_label,
    week_bounds,
)
from ..infra.clock import MSK
from ..infra.db import fetch_all, fetch_one, transaction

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
    conn: sqlite3.Connection, clock, journal, *, catch_up: bool = False, transport=None
) -> list[int]:
    """Недельная проверка по всем бизнесам с активными источниками (MES-D219)."""
    rows = fetch_all(
        conn, "SELECT DISTINCT business_id FROM market_source WHERE status = 'active'"
              " ORDER BY business_id"
    )
    executed: list[int] = []
    for row in rows:
        business_id = int(row["business_id"])
        run_weekly(conn, business_id, now_iso=clock.now_iso(), journal=journal,
                   transport=transport)
        executed.append(business_id)
    if executed:
        journal.tech(
            "info", "MOD-MARKET", "market.run",
            "Недельная проверка источников завершена",
            {"businesses": len(executed), "catch_up": bool(catch_up)},
        )
    return executed
