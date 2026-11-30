"""Аналитика цикла и показатель успеха (FR-06, MES-D204–MES-D210).

Отчёт считается по событиям истории обращений и снимкам занятости.
Удалённые карточки представлены недельными обезличенными итогами
(`anonymized_aggregate`): отчёт объединяет их с расчётом по существующим
карточкам. Итоги, сохранённые до этапа 5, показываются как неполные
(MES-D206). Персональные данные в отчёт и журналы не попадают.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from typing import Any, Iterable

from ..domain.analytics import (
    METRIC_LABELS,
    METRIC_ORDER,
    STATUS_LABELS,
    UNKNOWN_GROUP_LABEL,
    UNKNOWN_SOURCE,
    attribute_events,
    chinese_status,
    classify_source,
    normalize_source,
    percent,
    seats_status,
)
from ..domain.periods import (
    evaluation_window,
    month_bounds,
    parse_day,
    week_bounds,
    week_inside,
    weeks_in_period,
)
from ..infra.clock import MSK
from ..infra.db import fetch_all, fetch_one, transaction
from ..infra.sanitize import sanitize_text
from .business import get_business_setting, set_business_setting
from .groups import list_groups, load_overview

SOURCES_KEY = "analytics.sources"
VERSION_METRIC = "analytics_version"
SUCCESS_METRIC = "success_check"
TARGET_MARK = "баба-клава"
CHINESE_MARK = "китай"
TARGET_BASE_SEATS = 33
TARGET_BASE_KNOWN = 67
TARGET_SEATS = 45
TARGET_CHINESE_PCT = 70
TARGET_BASE_AT = "2026-11-18"
SOURCE_LIMIT = 50
SOURCE_LENGTH = 60
# Показатели, которые сохраняются в недельных итогах, но не входят в MES-D143.
EXTRA_METRICS = ("trials_scheduled", "returns", "clients", "refusals")
AGGREGATE_METRICS = ("trials_done", "enrollments") + EXTRA_METRICS


class AnalyticsError(ValueError):
    pass


def is_target_business(name: object) -> bool:
    """Цели MES-D107 относятся только к «БАБА-КЛАВА» (MES-D209)."""
    return TARGET_MARK in normalize_source(name)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _parse_moment(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def get_sources(conn: sqlite3.Connection, business_id: int) -> list[str]:
    raw = get_business_setting(conn, business_id, SOURCES_KEY)
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(item) for item in items if str(item).strip()]


def set_sources(
    conn: sqlite3.Connection, business_id: int, raw: str, now_iso: str
) -> list[str]:
    """Сохраняет согласованный перечень источников (MES-D208)."""
    prepared: list[str] = []
    seen: set[str] = set()
    for chunk in (raw or "").replace(";", "\n").replace(",", "\n").split("\n"):
        name = " ".join(chunk.split())[:SOURCE_LENGTH]
        key = normalize_source(name)
        if not key or key in seen:
            continue
        seen.add(key)
        prepared.append(name)
        if len(prepared) >= SOURCE_LIMIT:
            break
    set_business_setting(conn, business_id, SOURCES_KEY, _json(prepared), now_iso)
    return prepared


def suggested_sources(conn: sqlite3.Connection, business_id: int) -> list[str]:
    """Текущие источники из карточек как подсказка оператору (с маскированием ПД)."""
    rows = fetch_all(
        conn,
        "SELECT DISTINCT source FROM inquiry WHERE business_id = ? AND source IS NOT NULL",
        (business_id,),
    )
    result: list[str] = []
    seen: set[str] = set()
    for row in rows:
        label = sanitize_text(str(row["source"] or "")).strip()[:SOURCE_LENGTH]
        key = normalize_source(label)
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(label)
    return sorted(result)


def _group_labels(conn: sqlite3.Connection, business_id: int) -> dict[int, str]:
    """Подписи групп бизнеса для отчёта (направление, возраст, расписание)."""
    from ..domain.groups import format_schedule

    rows = fetch_all(
        conn,
        "SELECT g.id, d.name AS direction, COALESCE(g.age_group, d.age_group) AS age_group,"
        " (SELECT group_concat(s.weekday || '=' || s.start_time, ';')"
        "   FROM study_group_schedule s WHERE s.group_id = g.id) AS schedule_raw"
        " FROM study_group g JOIN direction d ON d.id = g.direction_id"
        " WHERE g.business_id = ? ORDER BY d.name, g.id",
        (business_id,),
    )
    labels: dict[int, str] = {}
    for row in rows:
        parts = [str(row["direction"])]
        if row["age_group"]:
            parts.append(str(row["age_group"]))
        schedule = format_schedule(str(row["schedule_raw"] or ""))
        if schedule and schedule != "не сообщено":
            parts.append(schedule)
        labels[int(row["id"])] = " · ".join(parts)
    return labels


def _aggregate_rows(
    conn: sqlite3.Connection, business_id: int, start: date, end: date
) -> dict[str, Any]:
    """Недельные итоги удалённых карточек: учитываются полностью попавшие недели."""
    rows = fetch_all(
        conn,
        "SELECT period_start, period_end, metric, dimension_json, value"
        " FROM anonymized_aggregate WHERE business_id = ? AND metric <> ?"
        " AND period_start <= ? AND period_end >= ?",
        (business_id, SUCCESS_METRIC, end.isoformat(), start.isoformat()),
    )
    versioned = {
        (str(row["period_start"]), str(row["period_end"]))
        for row in rows
        if row["metric"] == VERSION_METRIC
    }
    inside = [
        row for row in rows
        if week_inside(start, end, (str(row["period_start"]), str(row["period_end"])))
    ]
    partial = {
        (str(row["period_start"]), str(row["period_end"]))
        for row in rows
        if not week_inside(start, end, (str(row["period_start"]), str(row["period_end"])))
    }
    totals: dict[str, int] = {}
    by_source: dict[str, int] = {}
    legacy_sources: dict[str, int] = {}
    by_group: dict[int, dict[str, int]] = {}
    unknown_group = 0
    legacy_weeks: set[tuple[str, str]] = set()
    weeks: dict[tuple[str, str], dict[str, int]] = {}
    for row in inside:
        metric = str(row["metric"])
        if metric == VERSION_METRIC:
            continue
        value = int(row["value"] or 0)
        week = (str(row["period_start"]), str(row["period_end"]))
        try:
            dimension = json.loads(str(row["dimension_json"] or "{}"))
        except (TypeError, ValueError):
            dimension = {}
        if week not in versioned:
            legacy_weeks.add(week)
        if metric == "inquiries_by_source":
            source = str(dimension.get("source") or UNKNOWN_SOURCE)
            if week not in versioned:
                source = sanitize_text(source) or UNKNOWN_SOURCE
                legacy_sources[source] = legacy_sources.get(source, 0) + value
            else:
                by_source[source] = by_source.get(source, 0) + value
        elif metric.endswith("_by_group"):
            group_id = dimension.get("group_id")
            base = metric[: -len("_by_group")]
            if group_id is None:
                unknown_group += value
            else:
                bucket = by_group.setdefault(int(group_id), {})
                bucket[base] = bucket.get(base, 0) + value
            continue
        elif metric in AGGREGATE_METRICS or metric == "inquiries":
            totals[metric] = totals.get(metric, 0) + value
        else:
            continue
        bucket = weeks.setdefault(week, {})
        bucket[metric] = bucket.get(metric, 0) + value
    return {
        "totals": totals,
        "by_source": by_source,
        "legacy_sources": legacy_sources,
        "sources_total": sum(by_source.values()) + sum(legacy_sources.values()),
        "by_group": by_group,
        "unknown_group": unknown_group,
        "legacy_weeks": sorted(legacy_weeks),
        "partial_weeks": sorted(partial),
        "weeks": weeks,
    }


def report(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    start: date,
    end: date,
    today: date,
    now_iso: str,
) -> dict[str, Any]:
    """Отчёт «обращение → пробное → запись → заполнение» за период (FR-06)."""
    if end < start:
        raise AnalyticsError("Дата окончания периода раньше даты начала")
    allowed = get_sources(conn, business_id)
    rows_raw = fetch_all(
        conn,
        "SELECT e.id AS event_id, e.inquiry_id, e.type, e.occurred_at, e.from_group_id,"
        " e.to_group_id, i.group_id, i.source"
        " FROM inquiry_event e JOIN inquiry i ON i.id = e.inquiry_id"
        " WHERE i.business_id = ?",
        (business_id,),
    )
    rows: list[dict[str, Any]] = []
    undated = 0
    for row in rows_raw:
        moment = _parse_moment(row["occurred_at"])
        if moment is None:
            undated += 1
            continue
        rows.append(
            {
                "event_id": int(row["event_id"]),
                "inquiry_id": int(row["inquiry_id"]),
                "type": str(row["type"]),
                "occurred_at": moment,
                "from_group_id": row["from_group_id"],
                "to_group_id": row["to_group_id"],
                "group_id": row["group_id"],
                "source": row["source"],
            }
        )
    totals: dict[str, int] = {key: 0 for key in METRIC_ORDER}
    by_source: dict[str, int] = {}
    by_group: dict[int, dict[str, int]] = {}
    weeks: dict[tuple[str, str], dict[str, int]] = {}
    unknown_group = 0
    for item in attribute_events(rows):
        moment = item["occurred_at"]
        day = moment.astimezone(MSK).date()
        if day < start or day > end:
            continue
        metric = str(item["metric"])
        totals[metric] = totals.get(metric, 0) + 1
        if metric == "inquiries":
            source = classify_source(item.get("source"), allowed)
            by_source[source] = by_source.get(source, 0) + 1
        group_id = item.get("group_id")
        if group_id is None:
            unknown_group += 1
        else:
            bucket = by_group.setdefault(int(group_id), {})
            bucket[metric] = bucket.get(metric, 0) + 1
        week = week_bounds(day)
        week_bucket = weeks.setdefault(week, {})
        week_bucket[metric] = week_bucket.get(metric, 0) + 1

    aggregates = _aggregate_rows(conn, business_id, start, end)
    for metric, value in aggregates["totals"].items():
        totals[metric] = totals.get(metric, 0) + value
    if "inquiries" not in aggregates["totals"]:
        # Старые итоги не содержат общего счётчика: он берётся из суммы по источникам.
        totals["inquiries"] = totals.get("inquiries", 0) + int(aggregates["sources_total"])
    for source, value in {**aggregates["by_source"], **aggregates["legacy_sources"]}.items():
        by_source[source] = by_source.get(source, 0) + value
    for group_id, metrics in aggregates["by_group"].items():
        bucket = by_group.setdefault(group_id, {})
        for metric, value in metrics.items():
            bucket[metric] = bucket.get(metric, 0) + value
    unknown_group += int(aggregates["unknown_group"])
    for week, metrics in aggregates["weeks"].items():
        bucket = weeks.setdefault(week, {})
        for metric, value in metrics.items():
            bucket[metric] = bucket.get(metric, 0) + value

    labels = _group_labels(conn, business_id)
    group_rows = []
    for group_id, metrics in sorted(by_group.items()):
        group_rows.append(
            {
                "label": labels.get(group_id, f"группа №{group_id}"),
                "metrics": [
                    (METRIC_LABELS.get(key, key), metrics.get(key, 0))
                    for key in METRIC_ORDER
                    if metrics.get(key)
                ],
            }
        )
    if unknown_group:
        group_rows.append(
            {"label": UNKNOWN_GROUP_LABEL, "metrics": [("События без группы", unknown_group)]}
        )

    notes: list[str] = []
    if aggregates["legacy_weeks"]:
        notes.append(
            "Часть недель сохранена до этапа 5: назначенные пробные, повторные обращения,"
            " переходы в клиента и разбивка по группам по ним не сохранялись (MES-D206)."
        )
    if aggregates["partial_weeks"]:
        notes.append(
            "Часть недели выходит за границы периода: сохранённые недельные итоги за эти"
            " недели не включены, чтобы не показывать неполное значение как полное."
        )
    if undated:
        notes.append(f"События без корректной даты не учтены: {undated}.")
    if not allowed:
        notes.append(
            "Перечень источников не задан: все источники показаны как «другое или не указано»."
            " Задайте перечень, чтобы видеть каналы (MES-D208)."
        )
    if today < start or today > end:
        notes.append("Период не включает сегодняшнюю дату; данные могут быть ещё не внесены.")

    load_rows = []
    for group in list_groups(conn, business_id):
        free = group["free_seats"]
        if free is None and group["capacity"] is not None and group["enrolled"] is not None:
            # Пустое «Свободно» считается как вместимость минус занятые места (MES-D157).
            free = int(group["capacity"]) - int(group["enrolled"])
        load_rows.append(
            {
                "id": int(group["id"]),
                "label": labels.get(int(group["id"]), str(group["direction"])),
                "capacity": group["capacity"],
                "enrolled": group["enrolled"],
                "free_seats": free,
                "data_state": group["data_state"],
            }
        )

    return {
        "business_id": business_id,
        "period": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "weeks": len(weeks_in_period(start, end)),
        },
        "calculated_at": now_iso,
        "today": today.isoformat(),
        "totals": totals,
        "metrics": [(key, METRIC_LABELS[key], totals.get(key, 0)) for key in METRIC_ORDER],
        "by_source": sorted(
            ({"source": name, "count": value} for name, value in by_source.items()),
            key=lambda item: (-item["count"], item["source"]),
        ),
        "groups": group_rows,
        "weeks": [
            {
                "start": week[0],
                "end": week[1],
                "metrics": [
                    (METRIC_LABELS.get(key, key), value)
                    for key, value in sorted(metrics.items())
                    if value
                ],
            }
            for week, metrics in sorted(weeks.items())
        ],
        "load": {"overview": load_overview(conn, business_id), "groups": load_rows},
        "completeness": {
            "notes": notes,
            "legacy_weeks": len(aggregates["legacy_weeks"]),
            "undated_events": undated,
            "unknown_group_events": unknown_group,
            "sources_configured": bool(allowed),
        },
        "sources": allowed,
    }


def _business_row(conn: sqlite3.Connection, business_id: int) -> sqlite3.Row:
    row = fetch_one(conn, "SELECT * FROM business WHERE id = ?", (int(business_id),))
    if row is None:
        raise PermissionError("Бизнес недоступен для текущего профиля")
    return row


def targets(conn: sqlite3.Connection, business_id: int) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT code, baseline_value, baseline_at, target_value, due_months,"
        " launch_date, status FROM metric_target WHERE business_id = ? ORDER BY code",
        (int(business_id),),
    )


def ensure_targets(conn: sqlite3.Connection, business_id: int, now_iso: str) -> list[sqlite3.Row]:
    """Создаёт цели MES-D107 только для «БАБА-КЛАВА» (MES-D209)."""
    business = _business_row(conn, business_id)
    if not is_target_business(business["name"]):
        return targets(conn, business_id)
    with transaction(conn):
        conn.execute(
            "INSERT INTO metric_target (business_id, code, baseline_value, baseline_at,"
            " target_value, due_months, status, note) VALUES (?,?,?,?,?,?,?,'MES-D107')"
            " ON CONFLICT(business_id, code) DO NOTHING",
            (int(business_id), "seats_gain_other", TARGET_BASE_SEATS, TARGET_BASE_AT,
             TARGET_SEATS, 2, "planned"),
        )
        conn.execute(
            "INSERT INTO metric_target (business_id, code, baseline_value, baseline_at,"
            " target_value, due_months, status, note) VALUES (?,?,?,?,?,?,?,'MES-D107')"
            " ON CONFLICT(business_id, code) DO NOTHING",
            (int(business_id), "chinese_fill_pct", None, None,
             TARGET_CHINESE_PCT, 2, "no_data"),
        )
    return targets(conn, business_id)


def _parse_day_soft(value: object) -> date | None:
    text = str(value or "")[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _sum(values: Iterable[object]) -> int | None:
    numbers = [int(value) for value in values if value is not None]
    return sum(numbers) if numbers else None


def baseline_known_capacity(conn: sqlite3.Connection, business_id: int) -> int | None:
    """Известная вместимость базового снимка без китайского направления."""
    rows = fetch_all(
        conn,
        "SELECT s.capacity, s.enrolled, d.name AS direction FROM occupancy_snapshot s"
        " JOIN study_group g ON g.id = s.group_id"
        " JOIN direction d ON d.id = g.direction_id"
        " WHERE g.business_id = ? AND s.is_baseline = 1",
        (int(business_id),),
    )
    return _sum(row["capacity"] for row in rows
                if CHINESE_MARK not in normalize_source(row["direction"]))


def baseline_seats(conn: sqlite3.Connection, business_id: int) -> int | None:
    rows = fetch_all(
        conn,
        "SELECT s.enrolled, d.name AS direction FROM occupancy_snapshot s"
        " JOIN study_group g ON g.id = s.group_id"
        " JOIN direction d ON d.id = g.direction_id"
        " WHERE g.business_id = ? AND s.is_baseline = 1",
        (int(business_id),),
    )
    return _sum(row["enrolled"] for row in rows
                if CHINESE_MARK not in normalize_source(row["direction"]))


def set_launch_date(
    conn: sqlite3.Connection, business_id: int, value: str, today: date, now_iso: str
) -> date:
    """Фиксирует дату ограниченного запуска для целей MES-D107 (MES-D209)."""
    ensure_targets(conn, business_id, now_iso)
    if not targets(conn, business_id):
        raise AnalyticsError("Цели MES-D107 ведутся только для бизнеса «БАБА-КЛАВА»")
    launch = parse_day(value, "Дата запуска")
    if launch > today:
        raise AnalyticsError("Дата запуска не может быть в будущем")
    with transaction(conn):
        conn.execute(
            "UPDATE metric_target SET launch_date = ?, status = 'active' WHERE business_id = ?",
            (launch.isoformat(), int(business_id)),
        )
    return launch


def success(conn: sqlite3.Connection, business_id: int, today: date) -> dict[str, Any]:
    """Показатель успеха MES-D107: база, текущее значение, прирост, остаток до цели."""
    business = _business_row(conn, business_id)
    target_business = is_target_business(business["name"])
    rows = {row["code"]: row for row in targets(conn, business_id)}
    result: dict[str, Any] = {
        "business": business["name"],
        "target_business": target_business,
        "configured": bool(rows),
        "launch_date": None,
        "overall": "not_configured" if not (target_business and rows) else "awaiting_launch",
        "group_notes": [],
    }
    if not (target_business and rows):
        result["overall_label"] = STATUS_LABELS["not_configured"]
        return result
    seats_row = rows.get("seats_gain_other")
    chinese_row = rows.get("chinese_fill_pct")
    launch = _parse_day_soft(seats_row["launch_date"] if seats_row else None)
    groups = fetch_all(
        conn,
        "SELECT g.id, g.capacity, g.enrolled, d.name AS direction"
        " FROM study_group g JOIN direction d ON d.id = g.direction_id"
        " WHERE g.business_id = ? ORDER BY g.id",
        (int(business_id),),
    )
    other = [row for row in groups if CHINESE_MARK not in normalize_source(row["direction"])]
    chinese = [row for row in groups if CHINESE_MARK in normalize_source(row["direction"])]
    current_seats = _sum(row["enrolled"] for row in other)
    chinese_enrolled = _sum(row["enrolled"] for row in chinese)
    chinese_capacity = _sum(row["capacity"] for row in chinese)
    base_seats = (
        int(seats_row["baseline_value"])
        if seats_row is not None and seats_row["baseline_value"] is not None
        else baseline_seats(conn, business_id)
    )
    target_seats = int(seats_row["target_value"]) if seats_row is not None else TARGET_SEATS
    target_pct = int(chinese_row["target_value"]) if chinese_row is not None else TARGET_CHINESE_PCT
    result.update(
        {
            "baseline_seats": base_seats,
            # База MES-D107 — 33 из 67 известных мест; снимок в MES показывается отдельно.
            "baseline_known_capacity": TARGET_BASE_KNOWN,
            "baseline_snapshot_capacity": baseline_known_capacity(conn, business_id),
            "current_seats": current_seats,
            "current_capacity": _sum(row["capacity"] for row in other),
            "target_seats": target_seats,
            "target_pct": target_pct,
            "chinese_enrolled": chinese_enrolled,
            "chinese_capacity": chinese_capacity,
        }
    )
    result["gain"] = (
        None if base_seats is None or current_seats is None else current_seats - base_seats
    )
    result["remaining"] = None if current_seats is None else max(target_seats - current_seats, 0)
    result["chinese_pct"] = percent(chinese_enrolled, chinese_capacity)
    result["group_notes"] = [
        f"Группа №{int(row['id'])}: занятость или вместимость не сообщены"
        for row in other
        if row["enrolled"] is None or row["capacity"] is None
    ]
    if launch is None:
        result["seats_status"] = "awaiting_launch"
        result["chinese_status"] = "awaiting_launch"
    else:
        window_start, deadline = evaluation_window(launch)
        result["launch_date"] = launch.isoformat()
        result["evaluation_start"] = window_start.isoformat()
        result["deadline"] = deadline.isoformat()
        result["seats_status"] = seats_status(
            base_seats, current_seats, target_seats, deadline, today
        )
        result["chinese_status"] = chinese_status(
            result["chinese_pct"], deadline, today, target_pct=target_pct
        )
        if "no_data" in (result["seats_status"], result["chinese_status"]):
            result["overall"] = "no_data"
        elif result["seats_status"] == "met" and result["chinese_status"] == "met":
            result["overall"] = "met"
        elif today > deadline:
            result["overall"] = "missed"
        else:
            result["overall"] = "pending"
    result["seats_label"] = STATUS_LABELS.get(str(result["seats_status"]), "")
    result["chinese_label"] = STATUS_LABELS.get(str(result["chinese_status"]), "")
    result["overall_label"] = STATUS_LABELS.get(str(result["overall"]), "")
    return result


def save_monthly_check(
    conn: sqlite3.Connection,
    business_id: int,
    today: date,
    now_iso: str,
    *,
    catch_up: bool = False,
    manual: bool = False,
) -> dict[str, Any] | None:
    """Сохраняет обезличенную сверку показателя успеха за месяц (MES-D210).

    Сверка — снимок: повторный запуск за тот же месяц заменяет прежнюю запись.
    """
    summary = success(conn, business_id, today)
    if not summary.get("target_business") or not summary.get("configured"):
        return None
    if not summary.get("launch_date"):
        return None
    month_start, month_end = month_bounds(today)
    snapshot = {
        "overall": summary.get("overall"),
        "seats_status": summary.get("seats_status"),
        "chinese_status": summary.get("chinese_status"),
        "baseline_seats": summary.get("baseline_seats"),
        "current_seats": summary.get("current_seats"),
        "target_seats": summary.get("target_seats"),
        "gain": summary.get("gain"),
        "chinese_pct": summary.get("chinese_pct"),
        "chinese_capacity": summary.get("chinese_capacity"),
        "launch_date": summary.get("launch_date"),
        "deadline": summary.get("deadline"),
        "catch_up": bool(catch_up),
        "manual": bool(manual),
    }
    with transaction(conn):
        conn.execute(
            "DELETE FROM anonymized_aggregate WHERE business_id = ? AND metric = ?"
            " AND period_start = ? AND period_end = ?",
            (int(business_id), SUCCESS_METRIC, month_start, month_end),
        )
        conn.execute(
            "INSERT INTO anonymized_aggregate (business_id, period_start, period_end, metric,"
            " dimension_json, value, created_at) VALUES (?,?,?,?,?,?,?)",
            (int(business_id), month_start, month_end, SUCCESS_METRIC,
             _json(snapshot), int(summary.get("current_seats") or 0), now_iso),
        )
        for code, key in (("seats_gain_other", "seats_status"),
                          ("chinese_fill_pct", "chinese_status")):
            status = str(summary.get(key) or "no_data")
            # Промежуточные состояния цели хранятся как planned или active (MES-D107).
            if status == "awaiting_launch":
                status = "planned"
            elif status == "pending":
                status = "active"
            conn.execute(
                "UPDATE metric_target SET status = ? WHERE business_id = ? AND code = ?",
                (status, int(business_id), code),
            )
    return summary


def monthly_checks(conn: sqlite3.Connection, business_id: int, limit: int = 12) -> list[dict[str, Any]]:
    """Сохранённые ежемесячные сверки, начиная с последней."""
    rows = fetch_all(
        conn,
        "SELECT period_start, period_end, dimension_json FROM anonymized_aggregate"
        " WHERE business_id = ? AND metric = ? ORDER BY period_start DESC LIMIT ?",
        (int(business_id), SUCCESS_METRIC, int(limit)),
    )
    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            snapshot = json.loads(str(row["dimension_json"] or "{}"))
        except (TypeError, ValueError):
            snapshot = {}
        result.append(
            {
                "period_start": str(row["period_start"]),
                "period_end": str(row["period_end"]),
                "snapshot": snapshot,
            }
        )
    return result


def run_monthly_checks(conn: sqlite3.Connection, journal, clock, *, catch_up: bool = False) -> list[int]:
    """Формирует сверку за текущий месяц, если её ещё нет (MES-D210)."""
    today = date.fromisoformat(clock.today_iso())
    month_start, _ = month_bounds(today)
    executed: list[int] = []
    for row in fetch_all(conn, "SELECT DISTINCT business_id FROM metric_target"):
        business_id = int(row["business_id"])
        exists = fetch_one(
            conn,
            "SELECT 1 FROM anonymized_aggregate WHERE business_id = ? AND metric = ?"
            " AND period_start = ?",
            (business_id, SUCCESS_METRIC, month_start),
        )
        if exists is not None:
            continue
        is_catch_up = catch_up or today.day != 1
        summary = save_monthly_check(
            conn, business_id, today, clock.now_iso(), catch_up=is_catch_up
        )
        if summary is None:
            continue
        journal.tech(
            "info", "MOD-ANALYTICS", "analytics.monthly_check",
            "Сформирована ежемесячная сверка показателя успеха",
            {"business_id": business_id, "catch_up": is_catch_up},
        )
        journal.audit("analytics.check", entity="metric_target",
                      entity_id=str(business_id), business_id=business_id)
        executed.append(business_id)
    return executed
