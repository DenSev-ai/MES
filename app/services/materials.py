"""Материалы, разрешения и запись о ручной публикации (FR-05).

Черновик создаётся без подтверждения. Передача материала во внешний канал
требует действующего разрешения по этому каналу, а платное размещение —
отдельного предварительного согласования (MES-D080, MES-D134).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ..domain.materials import (
    STATUS_LABELS,
    can_move,
    material_label,
    package_state,
    parse_date,
    parse_time,
    transfer_block_reason,
)
from ..domain.consent import block_reason
from ..infra.db import fetch_all, fetch_one, transaction
from .consent import ads_check

MATERIAL_STATUSES_FOR_PACKAGE = ("approved", "used")


class MaterialError(ValueError):
    pass


def _clean(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _ensure_business(conn: sqlite3.Connection, business_id: int) -> None:
    if fetch_one(conn, "SELECT id FROM business WHERE id = ?", (business_id,)) is None:
        raise MaterialError("Бизнес не найден")


MATERIAL_SELECT = (
    "SELECT m.id, m.business_id, m.title, m.kind, m.channel, m.content, m.file_path,"
    " m.ai_generated, m.ai_model, m.status, m.created_at, m.updated_at,"
    " (SELECT count(*) FROM material_publication p WHERE p.material_id = m.id)"
    "   AS publications_count,"
    " (SELECT max(p.published_on) FROM material_publication p WHERE p.material_id = m.id)"
    "   AS last_published_on,"
    " (SELECT group_concat(p.channel || ' · ' || p.published_on, '; ')"
    "   FROM material_publication p WHERE p.material_id = m.id) AS publications_summary,"
    " (SELECT count(*) FROM approval_item i WHERE i.material_id = m.id) AS packages_count"
    " FROM material m"
)


def _material_fields(title: str | None, content: str | None, channel: str | None):
    clean_title = _clean(title)
    clean_content = _clean(content)
    if clean_title is None:
        raise MaterialError("Укажите название материала")
    if clean_content is None:
        raise MaterialError("Текст материала обязателен")
    return clean_title, clean_content, _clean(channel)


def create_material(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    title: str | None,
    content: str | None,
    channel: str | None = None,
    now_iso: str,
    ai_generated: bool = False,
    ai_model: str | None = None,
) -> int:
    """Создаёт черновик материала; подтверждение не требуется (FR-05)."""
    clean_title, clean_content, clean_channel = _material_fields(title, content, channel)
    with transaction(conn):
        _ensure_business(conn, business_id)
        cursor = conn.execute(
            "INSERT INTO material (business_id, title, kind, channel, content, ai_generated,"
            " ai_model, status, created_at, updated_at)"
            " VALUES (?,?,'text',?,?,?,?,'draft',?,?)",
            (
                business_id,
                clean_title,
                clean_channel,
                clean_content,
                1 if ai_generated else 0,
                _clean(ai_model),
                now_iso,
                now_iso,
            ),
        )
        return int(cursor.lastrowid)


def get_material(conn: sqlite3.Connection, business_id: int, material_id: int) -> sqlite3.Row:
    row = fetch_one(
        conn, MATERIAL_SELECT + " WHERE m.id = ? AND m.business_id = ?", (material_id, business_id)
    )
    if row is None:
        raise PermissionError("Материал недоступен для текущего профиля")
    return row


def list_materials(conn: sqlite3.Connection, business_id: int) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        MATERIAL_SELECT + " WHERE m.business_id = ? ORDER BY m.updated_at DESC, m.id DESC",
        (business_id,),
    )


def update_material(
    conn: sqlite3.Connection,
    business_id: int,
    material_id: int,
    *,
    title: str | None,
    content: str | None,
    channel: str | None,
    now_iso: str,
    ai_generated: bool = False,
    ai_model: str | None = None,
) -> tuple[bool, bool]:
    """Обновляет материал; возвращает (изменено, возврат в черновик).

    Правка утверждённого или использованного материала возвращает его
    в «Черновик»: утверждение относилось к прежней редакции текста.
    """
    clean_title, clean_content, clean_channel = _material_fields(title, content, channel)
    clean_model = _clean(ai_model)
    with transaction(conn):
        current = get_material(conn, business_id, material_id)
        if (
            current["title"], current["content"], current["channel"],
            int(current["ai_generated"]), current["ai_model"],
        ) == (clean_title, clean_content, clean_channel, 1 if ai_generated else 0, clean_model):
            return False, False
        status = str(current["status"])
        reset = status in ("approved", "used")
        conn.execute(
            "UPDATE material SET title = ?, content = ?, channel = ?, status = ?, updated_at = ?,"
            " ai_generated = ?, ai_model = ?"
            " WHERE id = ? AND business_id = ?",
            (
                clean_title,
                clean_content,
                clean_channel,
                "draft" if reset else status,
                now_iso,
                1 if ai_generated else 0,
                clean_model,
                material_id,
                business_id,
            ),
        )
        return True, reset


def set_material_status(
    conn: sqlite3.Connection,
    business_id: int,
    material_id: int,
    target: str,
    now_iso: str,
) -> None:
    """Меняет статус материала только по разрешённым переходам."""
    with transaction(conn):
        current = get_material(conn, business_id, material_id)
        if not can_move(str(current["status"]), target):
            raise MaterialError(
                "Недопустимый переход статуса: "
                f"{STATUS_LABELS.get(str(current['status']), current['status'])} → "
                f"{STATUS_LABELS.get(target, target)}"
            )
        conn.execute(
            "UPDATE material SET status = ?, updated_at = ? WHERE id = ? AND business_id = ?",
            (target, now_iso, material_id, business_id),
        )


def apply_generated_text(
    conn: sqlite3.Connection,
    business_id: int,
    material_id: int,
    *,
    text: str | None,
    model: str | None,
    now_iso: str,
) -> bool:
    """Вставляет согласованный оператором ответ ИИ в текст материала (MES-D201).

    Сохраняется только ответ после нажатия «Ок»; текст задания не хранится.
    Возвращает True, если материал возвращён в черновик.
    """
    clean_text = _clean(text)
    if clean_text is None:
        raise MaterialError("Текст ответа пуст: вставлять нечего")
    with transaction(conn):
        current = get_material(conn, business_id, material_id)
        status = str(current["status"])
        reset = status in ("approved", "used")
        conn.execute(
            "UPDATE material SET content = ?, ai_generated = 1, ai_model = ?, status = ?,"
            " updated_at = ? WHERE id = ? AND business_id = ?",
            (
                clean_text,
                _clean(model),
                "draft" if reset else status,
                now_iso,
                material_id,
                business_id,
            ),
        )
        return reset


def approve_material(
    conn: sqlite3.Connection, business_id: int, material_id: int, now_iso: str
) -> None:
    """Утверждает материал; окончательное решение остаётся за оператором (MES-D034)."""
    set_material_status(conn, business_id, material_id, "approved", now_iso)


def archive_material(
    conn: sqlite3.Connection, business_id: int, material_id: int, now_iso: str
) -> None:
    """Переносит материал в архив; из архива допускается возврат в черновик."""
    set_material_status(conn, business_id, material_id, "archived", now_iso)


PACKAGE_SELECT = (
    "SELECT p.id, p.business_id, p.channel, p.audience, p.target_group_id, p.period_start,"
    " p.period_end, p.paid_placement, p.paid_approved_at, p.status, p.approved_at, p.revoked_at,"
    " p.created_at,"
    " (SELECT count(*) FROM approval_item i WHERE i.package_id = p.id) AS materials_count,"
    " g.age_group AS target_age_group, d.name AS target_direction"
    " FROM approval_package p"
    " LEFT JOIN study_group g ON g.id = p.target_group_id"
    " LEFT JOIN direction d ON d.id = g.direction_id"
)


def create_package(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    channel: str | None,
    period_start: str | None,
    period_end: str | None,
    audience: str | None = None,
    target_group_id: int | None = None,
    paid_placement: bool = False,
    material_ids: tuple[int, ...] = (),
    now_iso: str,
) -> int:
    """Создаёт черновик разрешения: один канал, состав материалов, период (FR-05).

    В разрешение включаются только утверждённые материалы: сначала оператор
    утверждает текст, затем оформляет разрешение на передачу.
    """
    clean_channel = _clean(channel)
    if clean_channel is None:
        raise MaterialError("Укажите канал разрешения: разрешение действует только для одного канала")
    try:
        start = parse_date(period_start, "Дата начала")
        end = parse_date(period_end, "Дата окончания")
    except ValueError as exc:
        raise MaterialError(str(exc)) from exc
    if end < start:
        raise MaterialError("Дата окончания не может быть раньше даты начала")
    if not material_ids:
        raise MaterialError("Выберите хотя бы один утверждённый материал")
    with transaction(conn):
        _ensure_business(conn, business_id)
        if target_group_id is not None and fetch_one(
            conn,
            "SELECT id FROM study_group WHERE id = ? AND business_id = ?",
            (target_group_id, business_id),
        ) is None:
            raise MaterialError("Группа не найдена в текущем бизнесе")
        for material_id in material_ids:
            row = fetch_one(
                conn,
                "SELECT id, status FROM material WHERE id = ? AND business_id = ?",
                (material_id, business_id),
            )
            if row is None:
                raise MaterialError("Материал не найден в текущем бизнесе")
            if str(row["status"]) not in MATERIAL_STATUSES_FOR_PACKAGE:
                raise MaterialError(
                    "В разрешение включаются только утверждённые материалы; у выбранного статус "
                    f"«{STATUS_LABELS.get(str(row['status']), row['status'])}»"
                )
        cursor = conn.execute(
            "INSERT INTO approval_package (business_id, channel, audience, target_group_id,"
            " period_start, period_end, paid_placement, status, created_at)"
            " VALUES (?,?,?,?,?,?,?,'draft',?)",
            (
                business_id,
                clean_channel,
                _clean(audience),
                target_group_id,
                start,
                end,
                1 if paid_placement else 0,
                now_iso,
            ),
        )
        package_id = int(cursor.lastrowid)
        conn.executemany(
            "INSERT INTO approval_item (package_id, material_id) VALUES (?,?)",
            [(package_id, material_id) for material_id in material_ids],
        )
        return package_id


def get_package(conn: sqlite3.Connection, business_id: int, package_id: int) -> sqlite3.Row:
    row = fetch_one(
        conn, PACKAGE_SELECT + " WHERE p.id = ? AND p.business_id = ?", (package_id, business_id)
    )
    if row is None:
        raise PermissionError("Разрешение недоступно для текущего профиля")
    return row


def list_packages(
    conn: sqlite3.Connection, business_id: int, today: str
) -> list[dict[str, object]]:
    """Список разрешений с действующим состоянием на указанную дату."""
    items: list[dict[str, object]] = []
    for row in fetch_all(
        conn, PACKAGE_SELECT + " WHERE p.business_id = ? ORDER BY p.id DESC", (business_id,)
    ):
        state = package_state(
            str(row["status"]), str(row["period_start"]), str(row["period_end"]), today
        )
        items.append(
            {
                **dict(row),
                "effective": state.effective,
                "is_active": state.active,
                "state_reason": state.reason,
            }
        )
    return items


def package_materials(conn: sqlite3.Connection, package_id: int) -> list[dict[str, object]]:
    rows = fetch_all(
        conn,
        "SELECT m.id, m.title, m.channel, m.status, m.content FROM approval_item i"
        " JOIN material m ON m.id = i.material_id WHERE i.package_id = ? ORDER BY m.id",
        (package_id,),
    )
    return [
        {
            **dict(row),
            "label": material_label(row["title"], row["content"], int(row["id"])),
            "status_label": STATUS_LABELS.get(str(row["status"]), str(row["status"])),
        }
        for row in rows
    ]


def activate_package(
    conn: sqlite3.Connection, business_id: int, package_id: int, now_iso: str
) -> None:
    """Активирует разрешение в пределах указанных дат (MES-D046, MES-D047).

    Автоматическое продление не предусмотрено: после срока нужно новое разрешение.
    """
    with transaction(conn):
        package = get_package(conn, business_id, package_id)
        if str(package["status"]) != "draft":
            raise MaterialError("Активировать можно только черновик разрешения")
        if int(package["materials_count"]) == 0:
            raise MaterialError("В разрешении нет материалов — активировать нельзя")
        conn.execute(
            "UPDATE approval_package SET status = 'active', approved_at = ?"
            " WHERE id = ? AND business_id = ?",
            (now_iso, package_id, business_id),
        )


def revoke_package(
    conn: sqlite3.Connection, business_id: int, package_id: int, now_iso: str
) -> None:
    """Отзывает разрешение досрочно: оставшиеся внешние действия не выполняются."""
    with transaction(conn):
        package = get_package(conn, business_id, package_id)
        status = str(package["status"])
        if status == "revoked":
            raise MaterialError("Разрешение уже отозвано")
        if status == "expired":
            raise MaterialError("Срок действия разрешения уже истёк")
        conn.execute(
            "UPDATE approval_package SET status = 'revoked', revoked_at = ?"
            " WHERE id = ? AND business_id = ?",
            (now_iso, package_id, business_id),
        )


def approve_paid_placement(
    conn: sqlite3.Connection, business_id: int, package_id: int, now_iso: str
) -> None:
    """Отдельное предварительное согласование платного размещения (MES-D080)."""
    with transaction(conn):
        package = get_package(conn, business_id, package_id)
        if not int(package["paid_placement"]):
            raise MaterialError("Разрешение не отмечено как платное размещение")
        if package["paid_approved_at"]:
            raise MaterialError("Платное размещение уже согласовано")
        conn.execute(
            "UPDATE approval_package SET paid_approved_at = ? WHERE id = ? AND business_id = ?",
            (now_iso, package_id, business_id),
        )


def available_materials(conn: sqlite3.Connection, business_id: int) -> list[sqlite3.Row]:
    """Материалы, которые можно включить в разрешение: утверждённые и использованные."""
    return fetch_all(
        conn,
        MATERIAL_SELECT
        + " WHERE m.business_id = ? AND m.status IN ('approved','used')"
        " ORDER BY m.id",
        (business_id,),
    )


@dataclass(frozen=True)
class TransferCheck:
    """Результат проверки передачи материала во внешний канал."""

    allowed: bool
    reason: str
    package_id: int | None
    package_channel: str | None


def check_transfer(
    conn: sqlite3.Connection,
    business_id: int,
    material_id: int,
    *,
    channel: str | None,
    today: str,
) -> TransferCheck:
    """Проверяет, разрешена ли передача материала во внешний канал.

    Материал должен быть утверждён и входить в действующее разрешение по тому же
    каналу; платное размещение дополнительно требует отдельного согласования.
    """
    material = fetch_one(
        conn,
        "SELECT id, status FROM material WHERE id = ? AND business_id = ?",
        (material_id, business_id),
    )
    if material is None:
        raise PermissionError("Материал недоступен для текущего профиля")
    if str(material["status"]) not in MATERIAL_STATUSES_FOR_PACKAGE:
        return TransferCheck(
            False, "Передача заблокирована: материал не утверждён.", None, None
        )
    clean_channel = _clean(channel)
    rows = fetch_all(
        conn,
        PACKAGE_SELECT
        + " JOIN approval_item i ON i.package_id = p.id"
        " WHERE i.material_id = ? AND p.business_id = ? ORDER BY p.id DESC",
        (material_id, business_id),
    )
    if not rows:
        return TransferCheck(
            False,
            "Передача заблокирована: материал не входит ни в одно разрешение.",
            None,
            None,
        )
    reasons: list[str] = []
    for row in rows:
        state = package_state(
            str(row["status"]), str(row["period_start"]), str(row["period_end"]), today
        )
        if not state.active:
            reasons.append(state.reason[:1].lower() + state.reason[1:])
            continue
        if clean_channel and str(row["channel"]) != clean_channel:
            reasons.append(f"разрешение оформлено на канал «{row['channel']}»")
            continue
        reason = transfer_block_reason(
            state,
            in_package=True,
            channel_matches=True,
            paid_placement=bool(row["paid_placement"]),
            paid_approved=row["paid_approved_at"] is not None,
        )
        if reason:
            reasons.append(reason)
            continue
        return TransferCheck(True, "", int(row["id"]), str(row["channel"]))
    reason = reasons[0] if reasons else "действующего разрешения нет"
    text = reason if reason.endswith(".") else f"Передача заблокирована: {reason}."
    return TransferCheck(False, text, None, None)


def record_publication(
    conn: sqlite3.Connection,
    business_id: int,
    material_id: int,
    *,
    channel: str | None,
    published_on: str | None,
    published_time: str | None = None,
    note: str | None = None,
    today: str,
    now_iso: str,
) -> int:
    """Фиксирует ручную публикацию: канал, дата, время и примечание (MES-D134).

    Запись не заменяет разрешение и не продлевает его срок; без записи факт
    публикации считается неподтверждённым.
    """
    clean_channel = _clean(channel)
    if clean_channel is None:
        raise MaterialError("Укажите канал публикации")
    try:
        date_value = parse_date(published_on, "Дата публикации")
        time_value = parse_time(published_time, "Время публикации")
    except ValueError as exc:
        raise MaterialError(str(exc)) from exc
    with transaction(conn):
        get_material(conn, business_id, material_id)
        ads = ads_check(conn, business_id)
        if not ads.allowed:
            raise MaterialError(block_reason("ads", ads, "Публикация"))
        check = check_transfer(
            conn, business_id, material_id, channel=clean_channel, today=today
        )
        if not check.allowed:
            raise MaterialError(check.reason)
        cursor = conn.execute(
            "INSERT INTO material_publication (material_id, package_id, channel, published_on,"
            " published_time, note, created_at) VALUES (?,?,?,?,?,?,?)",
            (
                material_id,
                check.package_id,
                clean_channel,
                date_value,
                time_value,
                _clean(note),
                now_iso,
            ),
        )
        conn.execute(
            "UPDATE material SET status = 'used', updated_at = ? WHERE id = ? AND business_id = ?",
            (now_iso, material_id, business_id),
        )
        return int(cursor.lastrowid)


def list_publications(
    conn: sqlite3.Connection, business_id: int, material_id: int | None = None
) -> list[sqlite3.Row]:
    """Записи о ручных публикациях бизнеса, при необходимости по материалу."""
    sql = (
        "SELECT p.id, p.material_id, p.package_id, p.channel, p.published_on, p.published_time,"
        " p.note, p.created_at, m.title, m.content FROM material_publication p"
        " JOIN material m ON m.id = p.material_id WHERE m.business_id = ?"
    )
    params: list[object] = [business_id]
    if material_id is not None:
        sql += " AND p.material_id = ?"
        params.append(material_id)
    sql += " ORDER BY p.published_on DESC, p.id DESC"
    return fetch_all(conn, sql, params)





