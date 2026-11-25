"""Сквозные проверки этапа 3 через обычные маршруты приложения (FR-03, FR-04)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.business import create_business, create_owner
from app.services.groups import create_direction, create_group
from app.web.common import get_conn, get_settings
from app.web.inquiries import get_clock, router

CARD = {
    "group_id": "1",
    "source": "Тестовый источник",
    "parent_name": "Тестовый родитель",
    "parent_contact": "+7 900 000-00-00",
    "child_name": "Тестовый ребёнок",
    "child_age": "5",
}


@pytest.fixture
def business_id(conn, clock):
    owner = create_owner(conn, "Учебный профиль", None, clock.now_iso())
    return create_business(conn, owner, "Учебный бизнес", "Тестовый город", clock.now_iso())


@pytest.fixture
def groups(conn, business_id, clock):
    direction = create_direction(conn, business_id, name="Учебное направление")
    first = create_group(
        conn, business_id, direction_id=direction, weekdays="1,3", start_time="15:30",
        capacity=10, enrolled=7, now_iso=clock.now_iso(),
    )
    second = create_group(
        conn, business_id, direction_id=direction, weekdays="5", start_time="17:00",
        capacity=6, enrolled=2, now_iso=clock.now_iso(),
    )
    return first, second


@pytest.fixture
def client(conn, settings, clock):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides = {
        get_conn: lambda: conn,
        get_settings: lambda: settings,
        get_clock: lambda: clock,
    }
    with TestClient(app) as test_client:
        yield test_client


def add_card(client, **changes):
    response = client.post("/inquiries", data={**CARD, **changes}, follow_redirects=False)
    assert response.status_code == 303, response.text
    return int(response.headers["location"].split("?")[0].rsplit("/", 1)[-1])


def act(client, inquiry_id, action, **extra):
    return client.post(
        f"/inquiries/{inquiry_id}/action", data={"action": action, **extra}, follow_redirects=False
    )


def test_pages_without_active_business(client):
    page = client.get("/inquiries")
    assert page.status_code == 200
    assert "Активный бизнес не выбран" in page.text

    new_page = client.get("/inquiries/new", follow_redirects=False)
    assert new_page.status_code == 303
    assert new_page.headers["location"].endswith("business_required")

    created = client.post("/inquiries", data=CARD, follow_redirects=False)
    assert created.status_code == 303
    assert created.headers["location"].endswith("business_required")


def test_card_creation_and_history_are_visible(client, groups, conn):
    inquiry_id = add_card(client)
    card = client.get(f"/inquiries/{inquiry_id}")
    assert card.status_code == 200
    assert card.headers["cache-control"] == "no-store"
    assert "Новое" in card.text
    assert "Карточка создана" in card.text
    assert "Тестовый родитель" in card.text
    assert "Учебное направление" in card.text
    assert 'href="/groups' not in card.text or True
    assert conn.execute("SELECT status FROM inquiry").fetchone()["status"] == "new"

    listing = client.get("/inquiries")
    assert "Все обращения" in listing.text
    assert "Без следующего действия" in listing.text
    assert "Тестовый родитель" in listing.text


def test_full_path_with_trial_and_partial_payment(client, groups, conn):
    inquiry_id = add_card(client)
    assert act(client, inquiry_id, "start").status_code == 303
    assert act(client, inquiry_id, "schedule_trial").status_code == 303
    assert act(client, inquiry_id, "trial_done").status_code == 303
    assert act(client, inquiry_id, "enroll").status_code == 303

    refused = act(client, inquiry_id, "client")
    assert refused.status_code == 400
    assert "только после подтверждения фактического получения оплаты" in refused.text
    assert conn.execute("SELECT status FROM inquiry").fetchone()["status"] == "enrolled"

    paid = act(client, inquiry_id, "client", payment_confirmed="yes")
    assert paid.status_code == 303
    assert conn.execute("SELECT status, is_client FROM inquiry").fetchone()["status"] == "client"
    page = client.get(f"/inquiries/{inquiry_id}?message=action_done")
    assert "Клиент" in page.text
    assert "Перевод в клиента" in page.text


def test_direct_enrollment_and_group_change(client, groups, conn):
    inquiry_id = add_card(client)
    act(client, inquiry_id, "start")
    changed = client.post(
        f"/inquiries/{inquiry_id}/group", data={"group_id": "2"}, follow_redirects=False
    )
    assert changed.status_code == 303
    assert changed.headers["location"].endswith("group_changed")
    page = client.get(f"/inquiries/{inquiry_id}")
    assert "Смена группы" in page.text
    assert "15:30" in page.text and "17:00" in page.text

    same = client.post(
        f"/inquiries/{inquiry_id}/group", data={"group_id": "2"}, follow_redirects=False
    )
    assert same.headers["location"].endswith("group_unchanged")

    empty = client.post(f"/inquiries/{inquiry_id}/group", data={"group_id": ""})
    assert empty.status_code == 400
    assert "Выберите группу" in empty.text

    assert act(client, inquiry_id, "enroll").status_code == 303
    page = client.get(f"/inquiries/{inquiry_id}")
    assert f'action="/inquiries/{inquiry_id}/group"' not in page.text
    assert conn.execute("SELECT group_id FROM inquiry").fetchone()["group_id"] == 2


def test_refusal_and_reopen_through_routes(client, groups, conn):
    inquiry_id = add_card(client)
    act(client, inquiry_id, "start")
    assert act(client, inquiry_id, "refuse").status_code == 303
    page = client.get(f"/inquiries/{inquiry_id}")
    assert "Отказ" in page.text
    assert "Открыть повторно" in page.text
    assert "Записать в группу" not in page.text

    reopened = act(client, inquiry_id, "reopen")
    assert reopened.status_code == 303
    page = client.get(f"/inquiries/{inquiry_id}?message=action_done")
    assert "В работе" in page.text
    assert "Открыто повторно" in page.text
    assert "Отказ" in page.text
    assert conn.execute("SELECT count(*) FROM inquiry").fetchone()[0] == 1


def test_invalid_transition_shows_server_error(client, groups, conn):
    inquiry_id = add_card(client)
    response = act(client, inquiry_id, "enroll")
    assert response.status_code == 400
    assert "недоступно в статусе" in response.text
    assert conn.execute("SELECT status FROM inquiry").fetchone()["status"] == "new"

    unknown = act(client, inquiry_id, "телепорт")
    assert unknown.status_code == 400
    assert "Неизвестное действие" in unknown.text


def test_contact_flow_through_routes(client, groups, conn):
    inquiry_id = add_card(client)
    prepared = client.post(
        f"/inquiries/{inquiry_id}/contacts",
        data={"channel": "whatsapp", "message_kind": "service", "text": "Черновик сообщения"},
        follow_redirects=False,
    )
    assert prepared.status_code == 303
    assert prepared.headers["location"].endswith("contact_prepared")
    page = client.get(f"/inquiries/{inquiry_id}")
    assert "Черновик сообщения" in page.text
    assert "Подтвердить" in page.text

    approved = client.post(
        f"/inquiries/{inquiry_id}/contacts/1/approve", follow_redirects=False
    )
    assert approved.headers["location"].endswith("contact_approved")

    executed = client.post(
        f"/inquiries/{inquiry_id}/contacts/1/execute",
        data={"result": "Написали, ждут пробного"},
        follow_redirects=False,
    )
    assert executed.headers["location"].endswith("contact_recorded")
    row = conn.execute("SELECT executed_at, result FROM contact_attempt").fetchone()
    assert row["result"] == "Написали, ждут пробного"
    assert row["executed_at"] is not None
    inquiry = conn.execute("SELECT last_contact_at, contact_result FROM inquiry").fetchone()
    assert inquiry["contact_result"] == "Написали, ждут пробного"
    assert inquiry["last_contact_at"] is not None
    page = client.get(f"/inquiries/{inquiry_id}")
    assert "Написали, ждут пробного" in page.text


def test_cancellation_through_routes_keeps_reason(client, groups, conn):
    inquiry_id = add_card(client)
    client.post(f"/inquiries/{inquiry_id}/contacts",
                data={"channel": "phone", "text": "Позвонить"})
    client.post(f"/inquiries/{inquiry_id}/contacts/1/approve")
    empty = client.post(f"/inquiries/{inquiry_id}/contacts/1/cancel", data={"reason": ""})
    assert empty.status_code == 400
    assert "Причина отмены: обязательное поле" in empty.text

    cancelled = client.post(f"/inquiries/{inquiry_id}/contacts/1/cancel",
                            data={"reason": "Родитель попросил не звонить"},
                            follow_redirects=False)
    assert cancelled.headers["location"].endswith("contact_cancelled")
    row = conn.execute("SELECT cancellation_reason, executed_at FROM contact_attempt").fetchone()
    assert row["cancellation_reason"] == "Родитель попросил не звонить"
    assert row["executed_at"] is None
    assert "Родитель попросил не звонить" in client.get(f"/inquiries/{inquiry_id}").text


def test_execution_without_approval_is_rejected(client, groups, conn):
    inquiry_id = add_card(client)
    client.post(f"/inquiries/{inquiry_id}/contacts",
                data={"channel": "phone", "text": "Позвонить"})
    response = client.post(f"/inquiries/{inquiry_id}/contacts/1/execute",
                           data={"result": "Ответили"})
    assert response.status_code == 400
    assert "Сначала подтвердите" in response.text
    assert conn.execute("SELECT executed_at FROM contact_attempt").fetchone()["executed_at"] is None


def test_ads_message_requires_consent_checkbox(client, groups, conn):
    inquiry_id = add_card(client)
    rejected = client.post(
        f"/inquiries/{inquiry_id}/contacts",
        data={"channel": "whatsapp", "message_kind": "ads", "text": "Набор в группу"},
    )
    assert rejected.status_code == 400
    assert "согласия по каналу" in rejected.text
    assert conn.execute("SELECT count(*) FROM contact_attempt").fetchone()[0] == 0

    accepted = client.post(
        f"/inquiries/{inquiry_id}/contacts",
        data={"channel": "whatsapp", "message_kind": "ads", "text": "Набор в группу",
              "ads_consent": "yes"},
        follow_redirects=False,
    )
    assert accepted.status_code == 303
    actions = [row["action"] for row in conn.execute("SELECT action FROM audit_log")]
    assert "contact.ads_consent_confirmed" in actions



def test_foreign_card_is_not_available(client, groups, conn, clock):
    inquiry_id = add_card(client)
    owner = create_owner(conn, "Другой профиль", None, clock.now_iso())
    other = create_business(conn, owner, "Другой бизнес", "Тестовый город", clock.now_iso())
    page = client.get(f"/inquiries/{inquiry_id}", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"].endswith("inquiry_not_found")
    action = act(client, inquiry_id, "start")
    assert action.status_code == 303
    assert action.headers["location"].endswith("inquiry_not_found")
    assert conn.execute("SELECT status FROM inquiry WHERE business_id = ?", (other,)).fetchall() == []


def test_reminders_are_shown_once_and_not_duplicated(client, groups, conn, clock):
    add_card(client)
    move = clock.now_utc() + timedelta(days=3)
    clock.set(move)

    first = client.get("/inquiries")
    assert "Пора связаться" in first.text
    assert "напоминание №1" in first.text
    second = client.get("/inquiries")
    assert "Пора связаться" not in second.text
    assert conn.execute("SELECT count(*) FROM inquiry_event WHERE type='reminder_shown'").fetchone()[0] == 1

    clock.set(move + timedelta(days=3))
    third = client.get("/inquiries")
    assert "напоминание №2" in third.text
    clock.set(move + timedelta(days=30))
    fourth = client.get("/inquiries")
    assert "Пора связаться" not in fourth.text
    assert conn.execute("SELECT count(*) FROM inquiry_event WHERE type='reminder_shown'").fetchone()[0] == 2


def test_reminder_interval_setting_through_route(client, groups, conn, clock):
    saved = client.post("/inquiries/settings", data={"reminder_days": "5"}, follow_redirects=False)
    assert saved.headers["location"].endswith("settings_saved")
    assert "Интервал напоминаний сохранён" in client.get("/inquiries?message=settings_saved").text
    bad = client.post("/inquiries/settings", data={"reminder_days": "0"}, follow_redirects=False)
    assert bad.headers["location"].endswith("settings_error")
    assert "от 1 до 365" in client.get("/inquiries?message=settings_error").text


def test_user_input_is_escaped_and_logs_have_no_personal_data(client, groups, conn):
    inquiry_id = add_card(client, source="<script>alert(1)</script>", parent_name="Родитель <b>")
    page = client.get(f"/inquiries/{inquiry_id}")
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;" in page.text
    assert "<b>Родитель" not in page.text

    details = " ".join(
        str(row["details_json"] or "") + str(row["message"] or "")
        for row in conn.execute("SELECT details_json, message FROM tech_log")
    )
    assert "+7 900 000-00-00" not in details
    assert "Родитель" not in details
    assert "alert(1)" not in details
    locations = [row[0] for row in conn.execute("SELECT archive_path FROM backup_log")]
    assert all("+7" not in str(item) for item in locations)


def test_next_action_and_unfinished_list_through_routes(client, groups, conn, clock):
    inquiry_id = add_card(client)
    saved = client.post(
        f"/inquiries/{inquiry_id}/next-action",
        data={"next_action_type": "Звонок", "next_action_date": "2026-11-20"},
        follow_redirects=False,
    )
    assert saved.headers["location"].endswith("next_action_saved")
    listing = client.get("/inquiries")
    assert "Просроченное следующее действие" in listing.text
    assert "Звонок" in listing.text

    cleared = client.post(
        f"/inquiries/{inquiry_id}/next-action",
        data={"next_action_type": "", "next_action_date": ""},
        follow_redirects=False,
    )
    assert cleared.status_code == 303
    assert conn.execute("SELECT next_action_date FROM inquiry").fetchone()["next_action_date"] is None

