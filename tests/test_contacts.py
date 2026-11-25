"""T-FR04: повторный контакт, отмена и напоминания с подменой часов."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.services.business import create_business, create_owner
from app.services.contacts import (
    ContactError,
    approve_contact,
    cancel_approval,
    claim_reminders,
    get_reminder_days,
    list_contacts,
    prepare_contact,
    record_execution,
    reminder_candidates,
    reminder_state,
    set_reminder_days,
)
from app.services.groups import create_direction, create_group
from app.services.inquiries import apply_action, create_inquiry


@pytest.fixture
def business_id(conn, clock):
    owner = create_owner(conn, "Учебный профиль", None, clock.now_iso())
    return create_business(conn, owner, "Учебный бизнес", "Тестовый город", clock.now_iso())


@pytest.fixture
def group_id(conn, business_id, clock):
    direction = create_direction(conn, business_id, name="Учебное направление")
    return create_group(
        conn, business_id, direction_id=direction, weekdays="1,3", start_time="15:30",
        capacity=10, enrolled=7, now_iso=clock.now_iso(),
    )


def make_card(conn, business_id, group_id, clock):
    return create_inquiry(
        conn,
        business_id,
        group_id=group_id,
        source="Тестовый источник",
        parent_name="Тестовый родитель",
        parent_contact="+7 900 000-00-00",
        child_name="Тестовый ребёнок",
        child_age="5",
        now_iso=clock.now_iso(),
    )


def move_clock(clock, days: int, hours: int = 0) -> None:
    """Передвигает часы вперёд от текущего момента (инъекция времени в тестах)."""
    clock.set(clock.now_utc() + timedelta(days=days, hours=hours))


def test_prepare_approve_execute_updates_last_contact(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)
    attempt_id = prepare_contact(
        conn, business_id, inquiry_id, channel="whatsapp", text="Черновик сообщения",
        now_iso=clock.now_iso(),
    )
    contacts = list_contacts(conn, business_id, inquiry_id)
    assert [item["state"] for item in contacts] == ["подготовлено"]
    assert contacts[0]["channel_label"] == "WhatsApp"

    assert approve_contact(conn, business_id, inquiry_id, attempt_id, now_iso=clock.now_iso()) is True
    assert approve_contact(conn, business_id, inquiry_id, attempt_id, now_iso=clock.now_iso()) is False
    assert list_contacts(conn, business_id, inquiry_id)[0]["state"] == "подтверждено"

    move_clock(clock, 1)
    executed = record_execution(
        conn, business_id, inquiry_id, attempt_id, result="Дозвонились, перенос на четверг",
        now_iso=clock.now_iso(),
    )
    assert executed["executed_at"] == clock.now_iso()
    card = conn.execute("SELECT last_contact_at, contact_result FROM inquiry").fetchone()
    assert card["last_contact_at"] == clock.now_iso()
    assert card["contact_result"] == "Дозвонились, перенос на четверг"
    assert list_contacts(conn, business_id, inquiry_id)[0]["state"] == "выполнен"

    with pytest.raises(ContactError):
        record_execution(conn, business_id, inquiry_id, attempt_id, result="Повтор",
                         now_iso=clock.now_iso())


def test_execution_without_approval_is_rejected(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)
    attempt_id = prepare_contact(
        conn, business_id, inquiry_id, channel="phone", text="Позвонить", now_iso=clock.now_iso()
    )
    with pytest.raises(ContactError):
        record_execution(conn, business_id, inquiry_id, attempt_id, result="Ответили",
                         now_iso=clock.now_iso())
    assert conn.execute("SELECT executed_at FROM contact_attempt").fetchone()["executed_at"] is None
    assert conn.execute("SELECT last_contact_at FROM inquiry").fetchone()["last_contact_at"] is None


def test_cancellation_saves_reason_and_blocks_execution(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)
    attempt_id = prepare_contact(
        conn, business_id, inquiry_id, channel="telegram", text="Текст", now_iso=clock.now_iso()
    )
    with pytest.raises(ContactError):
        cancel_approval(conn, business_id, inquiry_id, attempt_id, reason="Передумали",
                        now_iso=clock.now_iso())
    approve_contact(conn, business_id, inquiry_id, attempt_id, now_iso=clock.now_iso())
    reason = cancel_approval(conn, business_id, inquiry_id, attempt_id,
                             reason="Родитель попросил не писать", now_iso=clock.now_iso())
    assert reason == "Родитель попросил не писать"

    row = conn.execute(
        "SELECT approval_cancelled_at, cancellation_reason, executed_at FROM contact_attempt"
    ).fetchone()
    assert row["cancellation_reason"] == "Родитель попросил не писать"
    assert row["approval_cancelled_at"] is not None
    assert row["executed_at"] is None
    assert list_contacts(conn, business_id, inquiry_id)[0]["state"] == "отменено"

    with pytest.raises(ContactError):
        record_execution(conn, business_id, inquiry_id, attempt_id, result="Ответили",
                         now_iso=clock.now_iso())
    with pytest.raises(ContactError):
        cancel_approval(conn, business_id, inquiry_id, attempt_id, reason="Ещё раз",
                        now_iso=clock.now_iso())
    with pytest.raises(ContactError):
        cancel_approval(conn, business_id, inquiry_id, attempt_id, reason="   ",
                        now_iso=clock.now_iso())


def test_ads_message_requires_channel_consent(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)
    with pytest.raises(ContactError):
        prepare_contact(conn, business_id, inquiry_id, channel="whatsapp", text="Набор в группу",
                        message_kind="ads", now_iso=clock.now_iso())
    assert conn.execute("SELECT count(*) FROM contact_attempt").fetchone()[0] == 0

    attempt_id = prepare_contact(
        conn, business_id, inquiry_id, channel="whatsapp", text="Набор в группу",
        message_kind="ads", ads_consent=True, now_iso=clock.now_iso(),
    )
    assert attempt_id == 1


def test_completed_card_has_no_new_contacts(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)
    apply_action(conn, business_id, inquiry_id, "refuse", now_iso=clock.now_iso())
    with pytest.raises(ContactError):
        prepare_contact(conn, business_id, inquiry_id, channel="phone", text="Текст",
                        now_iso=clock.now_iso())


def test_foreign_ids_are_rejected(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)
    attempt_id = prepare_contact(conn, business_id, inquiry_id, channel="phone", text="Текст",
                                 now_iso=clock.now_iso())
    owner = create_owner(conn, "Другой профиль", None, clock.now_iso())
    other = create_business(conn, owner, "Другой бизнес", "Тестовый город", clock.now_iso())
    for call in (
        lambda: prepare_contact(conn, other, inquiry_id, channel="phone", text="Текст",
                                now_iso=clock.now_iso()),
        lambda: approve_contact(conn, other, inquiry_id, attempt_id, now_iso=clock.now_iso()),
        lambda: cancel_approval(conn, other, inquiry_id, attempt_id, reason="Причина",
                                now_iso=clock.now_iso()),
        lambda: record_execution(conn, other, inquiry_id, attempt_id, result="Ответили",
                                 now_iso=clock.now_iso()),
        lambda: list_contacts(conn, other, inquiry_id),
    ):
        with pytest.raises(PermissionError):
            call()
    assert conn.execute("SELECT approved_at FROM contact_attempt").fetchone()["approved_at"] is None



def test_first_reminder_waits_for_interval_from_arrival(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)

    move_clock(clock, 2)
    assert claim_reminders(conn, business_id, clock.now_utc(), 3) == []
    assert reminder_state(conn, business_id, inquiry_id, clock.now_utc(), 3)["due"] is False

    move_clock(clock, 1)
    state = reminder_state(conn, business_id, inquiry_id, clock.now_utc(), 3)
    assert state["due"] is True and state["reminder_no"] == 1
    assert state["reference"] == "поступление"

    claimed = claim_reminders(conn, business_id, clock.now_utc(), 3)
    assert [(item["inquiry_id"], item["reminder_no"]) for item in claimed] == [(inquiry_id, 1)]
    assert claim_reminders(conn, business_id, clock.now_utc(), 3) == []
    move_clock(clock, 2)
    assert claim_reminders(conn, business_id, clock.now_utc(), 3) == []
    shown = conn.execute("SELECT count(*) FROM inquiry_event WHERE type = 'reminder_shown'").fetchone()[0]
    assert shown == 1


def test_second_reminder_counts_from_first_and_limit_is_two(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)
    move_clock(clock, 3)
    assert claim_reminders(conn, business_id, clock.now_utc(), 3)[0]["reminder_no"] == 1

    move_clock(clock, 2)
    assert claim_reminders(conn, business_id, clock.now_utc(), 3) == []
    move_clock(clock, 4)
    claimed = claim_reminders(conn, business_id, clock.now_utc(), 3)
    assert [(item["inquiry_id"], item["reminder_no"]) for item in claimed] == [(inquiry_id, 2)]
    assert reminder_state(conn, business_id, inquiry_id, clock.now_utc(), 3)["shown"] == 2

    move_clock(clock, 30)
    assert claim_reminders(conn, business_id, clock.now_utc(), 3) == []
    assert reminder_candidates(conn, business_id, clock.now_utc(), 3) == []
    shown = conn.execute("SELECT count(*) FROM inquiry_event WHERE type = 'reminder_shown'").fetchone()[0]
    assert shown == 2


def test_contact_between_reminders_restarts_the_countdown(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)
    move_clock(clock, 3)
    assert claim_reminders(conn, business_id, clock.now_utc(), 3)[0]["reminder_no"] == 1

    attempt_id = prepare_contact(conn, business_id, inquiry_id, channel="phone", text="Позвонить",
                                 now_iso=clock.now_iso())
    approve_contact(conn, business_id, inquiry_id, attempt_id, now_iso=clock.now_iso())
    move_clock(clock, 4)
    record_execution(conn, business_id, inquiry_id, attempt_id, result="Созвонились",
                     now_iso=clock.now_iso())

    move_clock(clock, 2)
    assert claim_reminders(conn, business_id, clock.now_utc(), 3) == []
    move_clock(clock, 2)
    state = reminder_state(conn, business_id, inquiry_id, clock.now_utc(), 3)
    assert state["due"] is True and state["reminder_no"] == 2
    assert state["reference"] == "последний контакт"


def test_closed_and_finished_cards_do_not_get_reminders(conn, business_id, group_id, clock):
    inquiry_a = make_card(conn, business_id, group_id, clock)
    inquiry_b = make_card(conn, business_id, group_id, clock)
    apply_action(conn, business_id, inquiry_a, "refuse", now_iso=clock.now_iso())
    apply_action(conn, business_id, inquiry_b, "start", now_iso=clock.now_iso())
    apply_action(conn, business_id, inquiry_b, "enroll", now_iso=clock.now_iso())
    apply_action(conn, business_id, inquiry_b, "client", payment_confirmed=True,
                 now_iso=clock.now_iso())

    move_clock(clock, 10)
    assert claim_reminders(conn, business_id, clock.now_utc(), 3) == []
    shown = conn.execute("SELECT count(*) FROM inquiry_event WHERE type = 'reminder_shown'").fetchone()[0]
    assert shown == 0


def test_reminder_interval_is_configurable(conn, business_id, group_id, clock):
    inquiry_id = make_card(conn, business_id, group_id, clock)
    assert get_reminder_days(conn) == 3
    assert set_reminder_days(conn, "5", clock.now_iso()) == 5
    assert get_reminder_days(conn) == 5
    with pytest.raises(ContactError):
        set_reminder_days(conn, "0", clock.now_iso())
    with pytest.raises(ContactError):
        set_reminder_days(conn, "много", clock.now_iso())

    move_clock(clock, 4)
    assert claim_reminders(conn, business_id, clock.now_utc(), get_reminder_days(conn)) == []
    move_clock(clock, 1)
    claimed = claim_reminders(conn, business_id, clock.now_utc(), get_reminder_days(conn))
    assert claimed[0]["inquiry_id"] == inquiry_id

