"""Сроки хранения и уничтожение данных (FR-09, MES-D086).

Перед удалением обращений формируются недельные обезличенные итоги
(MES-D143, MES-D152): число обращений по источникам, число проведённых
пробных и записей в группы, снимок загрузки на конец недели по группам
с отдельным итогом по китайскому языку. Итоги пишутся в той же
транзакции, что и удаление; персональные данные в них не попадают.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from ..domain.analytics import attribute_events
from ..domain.periods import week_bounds as _week_bounds
from ..infra.clock import MSK, Clock
from ..infra.db import fetch_all, transaction
from ..infra.logging import Journal
from ..infra.sanitize import sanitize_text


def _cutoff_iso(now: datetime, retention_days: int) -> str:
    return (now - timedelta(days=retention_days)).isoformat(timespec="seconds")


def _parse_ts(value: object) -> datetime | None:
    """Разбирает метку времени SQLite; непонятная метка означает «нет данных»."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def week_bounds(moment: datetime) -> tuple[str, str]:
    """Границы недели по Москве: понедельник и воскресенье в ISO-датах."""
    return _week_bounds(moment.astimezone(MSK).date())


def _week_end_utc(period_end: str) -> datetime:
    """Начало следующего после недели дня по Москве в UTC: граница снимка."""
    next_day = date.fromisoformat(period_end) + timedelta(days=1)
    return datetime.combine(next_day, time(0, 0), tzinfo=MSK).astimezone(timezone.utc)


def _source_label(source: object) -> str:
    """Короткая обезличенная метка источника: без телефонов, email и длинного текста."""
    text = sanitize_text(str(source or "").strip())
    return text[:60] or "не указано"



def _dimension(value: dict[str, object]) -> str:
    """Стабильное представление измерения: одинаковый текст для одинаковой группы."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _upsert_count(
    conn: sqlite3.Connection,
    business_id: int,
    period_start: str,
    period_end: str,
    metric: str,
    dimension: dict[str, object],
    value: int,
    now_iso: str,
) -> None:
    """Счётчик недели накапливается: каждая неделя может удаляться частями."""
    conn.execute(
        "INSERT INTO anonymized_aggregate (business_id, period_start, period_end, metric,"
        " dimension_json, value, created_at) VALUES (?,?,?,?,?,?,?)"
        " ON CONFLICT(business_id, period_start, period_end, metric, dimension_json)"
        " DO UPDATE SET value = value + excluded.value",
        (business_id, period_start, period_end, metric, _dimension(dimension), value, now_iso),
    )


def _upsert_snapshot(
    conn: sqlite3.Connection,
    business_id: int,
    period_start: str,
    period_end: str,
    metric: str,
    dimension: dict[str, object],
    value: int,
    now_iso: str,
) -> None:
    """Снимок заменяется: состояние на конец недели от повторного запуска не растёт."""
    conn.execute(
        "INSERT INTO anonymized_aggregate (business_id, period_start, period_end, metric,"
        " dimension_json, value, created_at) VALUES (?,?,?,?,?,?,?)"
        " ON CONFLICT(business_id, period_start, period_end, metric, dimension_json)"
        " DO UPDATE SET value = excluded.value",
        (business_id, period_start, period_end, metric, _dimension(dimension), value, now_iso),
    )


def _occupancy_before(
    conn: sqlite3.Connection, group_id: int, moment_utc: datetime
) -> tuple[int | None, int | None] | None:
    """Занятость и вместимость группы до момента; отсутствие данных — None."""
    best: tuple[datetime, sqlite3.Row] | None = None
    for row in fetch_all(
        conn,
        "SELECT enrolled, capacity, captured_at FROM occupancy_snapshot WHERE group_id = ?",
        (group_id,),
    ):
        captured = _parse_ts(row["captured_at"])
        if captured is None or captured >= moment_utc:
            continue
        if best is None or captured > best[0]:
            best = (captured, row)
    if best is None:
        return None
    return best[1]["enrolled"], best[1]["capacity"]



def store_weekly_aggregates(
    conn: sqlite3.Connection,
    business_id: int,
    inquiries: list[sqlite3.Row],
    now_iso: str,
) -> None:
    """Сохраняет недельные обезличенные итоги по удаляемым обращениям (MES-D143).

    Вызывается внутри транзакции удаления: сначала итоги, затем удаление.
    Персональные данные не копируются, источник обезличивается и ограничивается
    по длине.
    """
    if not inquiries:
        return
    inquiry_ids = [int(row["id"]) for row in inquiries]
    placeholders = ",".join("?" * len(inquiry_ids))
    events = fetch_all(
        conn,
        "SELECT e.id AS event_id, e.inquiry_id, e.type, e.occurred_at, e.from_group_id,"
        " e.to_group_id, i.group_id, i.source FROM inquiry_event e"
        " JOIN inquiry i ON i.id = e.inquiry_id"
        f" WHERE e.inquiry_id IN ({placeholders})",
        inquiry_ids,
    )
    buckets: dict[tuple[str, str], dict[str, int]] = {}
    group_buckets: dict[tuple[str, str], dict[tuple[str, int | None], int]] = {}

    def bucket(moment: datetime) -> dict[str, int]:
        return buckets.setdefault(week_bounds(moment), {})

    for row in inquiries:
        created = _parse_ts(row["created_at"])
        if created is None:
            continue
        item = bucket(created)
        item["inquiries"] = item.get("inquiries", 0) + 1
        key = f"source:{_source_label(row['source'])}"
        item[key] = item.get(key, 0) + 1

    records: list[dict[str, object]] = []
    for row in events:
        moment = _parse_ts(row["occurred_at"])
        if moment is None:
            continue
        records.append(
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
    for record in attribute_events(records):
        moment = record["occurred_at"]
        week = week_bounds(moment)  # type: ignore[arg-type]
        item = buckets.setdefault(week, {})
        metric = str(record["metric"])
        if metric != "inquiries":
            # Обращения считаются по дате поступления карточки, а не по событию «created».
            item[metric] = item.get(metric, 0) + 1
        group_id = record.get("group_id")
        gkey = (metric, None if group_id is None else int(group_id))
        group_bucket = group_buckets.setdefault(week, {})
        group_bucket[gkey] = group_bucket.get(gkey, 0) + 1

    groups = fetch_all(
        conn,
        "SELECT g.id, d.name AS direction FROM study_group g"
        " JOIN direction d ON d.id = g.direction_id AND d.business_id = g.business_id"
        " WHERE g.business_id = ?",
        (business_id,),
    )
    for (period_start, period_end), item in buckets.items():
        for key, value in sorted(item.items()):
            if key.startswith("source:"):
                _upsert_count(conn, business_id, period_start, period_end,
                              "inquiries_by_source", {"source": key[7:]}, value, now_iso)
            else:
                _upsert_count(conn, business_id, period_start, period_end, key, {}, value, now_iso)

        for (metric, group_id), value in sorted(
            group_buckets.get((period_start, period_end), {}).items(),
            key=lambda pair: (pair[0][0], -1 if pair[0][1] is None else pair[0][1]),
        ):
            dimension = (
                {"group_id": group_id} if group_id is not None else {"group_unknown": True}
            )
            _upsert_count(
                conn, business_id, period_start, period_end,
                f"{metric}_by_group", dimension, value, now_iso,
            )
        # Маркер: неделя содержит расширенный состав итогов (MES-D206).
        _upsert_snapshot(
            conn, business_id, period_start, period_end, "analytics_version", {}, 1, now_iso
        )

        limit = _week_end_utc(period_end)
        chinese_enrolled: int | None = None
        chinese_capacity: int | None = None
        for group in groups:
            snapshot = _occupancy_before(conn, int(group["id"]), limit)
            if snapshot is None:
                continue
            enrolled, capacity = snapshot
            dimension = {"group_id": int(group["id"])}
            if enrolled is not None:
                _upsert_snapshot(conn, business_id, period_start, period_end,
                                 "occupancy_enrolled", dimension, int(enrolled), now_iso)
            if capacity is not None:
                _upsert_snapshot(conn, business_id, period_start, period_end,
                                 "occupancy_capacity", dimension, int(capacity), now_iso)
            if "китай" in str(group["direction"] or "").lower():
                if enrolled is not None:
                    chinese_enrolled = (chinese_enrolled or 0) + int(enrolled)
                if capacity is not None:
                    chinese_capacity = (chinese_capacity or 0) + int(capacity)
        if chinese_enrolled is not None:
            _upsert_snapshot(conn, business_id, period_start, period_end,
                             "chinese_enrolled", {}, chinese_enrolled, now_iso)
        if chinese_capacity is not None:
            _upsert_snapshot(conn, business_id, period_start, period_end,
                             "chinese_capacity", {}, chinese_capacity, now_iso)



def purge_expired(conn: sqlite3.Connection, journal: Journal, clock: Clock, files_dir: Path) -> dict[str, int]:
    """Удаляет данные старше срока хранения по каждому бизнесу.

    Возвращает количество удалённых записей по категориям. Персональные
    данные в журнал уничтожения не пишутся: только категория, число и основание.
    """
    removed: dict[str, int] = {}
    now = clock.now_utc()
    for business in fetch_all(conn, "SELECT id, retention_days, name FROM business"):
        business_id = int(business["id"])
        retention_days = int(business["retention_days"])
        cutoff = _cutoff_iso(now, retention_days)

        inquiries = fetch_all(
            conn,
            "SELECT id, source, created_at FROM inquiry"
            " WHERE business_id = ? AND COALESCE(last_contact_at, created_at) < ?",
            (business_id, cutoff),
        )
        inquiry_ids = [int(row["id"]) for row in inquiries]
        if inquiry_ids:
            placeholders = ",".join("?" * len(inquiry_ids))
            with transaction(conn):
                # Итоги фиксируются до удаления, в той же транзакции (MES-D143, MES-D152).
                store_weekly_aggregates(conn, business_id, list(inquiries), clock.now_iso())
                conn.execute(f"DELETE FROM inquiry WHERE id IN ({placeholders})", inquiry_ids)
                conn.execute(
                    "INSERT INTO deletion_log (business_id, category, record_count, basis, method, deleted_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (business_id, "inquiry", len(inquiry_ids),
                     f"retention_days={retention_days}", "delete_with_cascade", clock.now_iso()),
                )
            removed["inquiry"] = removed.get("inquiry", 0) + len(inquiry_ids)

        consents = fetch_all(
            conn,
            "SELECT id FROM consent WHERE business_id = ? AND given_at < ?",
            (business_id, cutoff),
        )
        if consents:
            with transaction(conn):
                conn.executemany("DELETE FROM consent WHERE id = ?", [(int(row["id"]),) for row in consents])
                conn.execute(
                    "INSERT INTO deletion_log (business_id, category, record_count, basis, method, deleted_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (business_id, "consent", len(consents),
                     f"retention_days={retention_days}", "delete", clock.now_iso()),
                )
            removed["consent"] = removed.get("consent", 0) + len(consents)

        photos = fetch_all(
            conn,
            "SELECT id, file_path FROM photo WHERE business_id = ? AND created_at < ?",
            (business_id, cutoff),
        )
        if photos:
            with transaction(conn):
                conn.executemany("DELETE FROM photo WHERE id = ?", [(int(row["id"]),) for row in photos])
                conn.execute(
                    "INSERT INTO deletion_log (business_id, category, record_count, basis, method, deleted_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (business_id, "photo", len(photos),
                     f"retention_days={retention_days}", "delete_file", clock.now_iso()),
                )
            for row in photos:
                candidate = files_dir / str(row["file_path"])
                if candidate.is_file():
                    candidate.unlink(missing_ok=True)
            removed["photo"] = removed.get("photo", 0) + len(photos)

        observations = fetch_all(
            conn,
            "SELECT id FROM market_observation WHERE business_id = ? AND retrieved_at < ?",
            (business_id, cutoff),
        )
        if observations:
            with transaction(conn):
                conn.executemany(
                    "DELETE FROM market_observation WHERE id = ?",
                    [(int(row["id"]),) for row in observations],
                )
                conn.execute(
                    "INSERT INTO deletion_log (business_id, category, record_count, basis, method,"
                    " deleted_at) VALUES (?,?,?,?,?,?)",
                    (business_id, "market_observation", len(observations),
                     f"retention_days={retention_days}", "delete", clock.now_iso()),
                )
            removed["market_observation"] = (
                removed.get("market_observation", 0) + len(observations)
            )

        snapshots = fetch_all(
            conn,
            "SELECT id FROM market_snapshot WHERE business_id = ? AND fetched_at < ?",
            (business_id, cutoff),
        )
        if snapshots:
            with transaction(conn):
                conn.executemany(
                    "DELETE FROM market_snapshot WHERE id = ?",
                    [(int(row["id"]),) for row in snapshots],
                )
                conn.execute(
                    "INSERT INTO deletion_log (business_id, category, record_count, basis, method,"
                    " deleted_at) VALUES (?,?,?,?,?,?)",
                    (business_id, "market_snapshot", len(snapshots),
                     f"retention_days={retention_days}", "delete", clock.now_iso()),
                )
            removed["market_snapshot"] = removed.get("market_snapshot", 0) + len(snapshots)

    if removed:
        journal.tech("info", "MOD-RETENTION", "retention.deleted", "Удалены данные по срокам хранения", removed)
        journal.audit("retention.purge", entity="retention", result="ok")
    return removed
