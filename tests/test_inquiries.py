"""T-FR03: клиентский цикл, переходы, история и смена группы (MES-D146–MES-D152)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.services.business import create_business, create_owner
from app.services.groups import create_direction, create_group
from app.services.inquiries import (
    InquiryError,
    apply_action,
    change_group,
    create_inquiry,
    describe,
    get_inquiry,
    history,
    list_inquiries,
    reopen,
    set_next_action,
    unfinished_buckets,
)

CARD = {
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


def make_card(conn, business_id, group_id, clock, **changes):
    data = {**CARD, **changes}
    return create_inquiry(
        conn,
        business_id,
        group_id=group_id,
        now_iso=clock.now_iso(),
        **data,
    )


def events(conn, inquiry_id):
    return [
        (row["type"], row["from_status"], row["to_status"])
        for row in conn.execute(
            "SELECT type, from_status, to_status FROM inquiry_event"
            " WHERE inquiry_id = ? ORDER BY occurred_at, id",
            (inquiry_id,),
        )
    ]


def test_t_fr03_02_group_is_required(conn, business_id, groups, clock):
    with pytest.raises(InquiryError):
        create_inquiry(
            conn, business_id, group_id=None, now_iso=clock.now_iso(), **CARD
        )
    with pytest.raises(InquiryError):
        make_card(conn, business_id, 999, clock)
    assert conn.execute("SELECT count(*) FROM inquiry").fetchone()[0] == 0


def test_required_fields_are_validated(conn, business_id, groups, clock):
    first, _ = groups
    for field in ("source", "parent_name", "parent_contact", "child_name"):
        with pytest.raises(InquiryError):
            make_card(conn, business_id, first, clock, **{field: "   "})
    with pytest.raises(InquiryError):
        make_card(conn, business_id, first, clock, child_age="101")
    with pytest.raises(InquiryError):
        make_card(conn, business_id, first, clock, next_action_date="31.12.2026")
    assert conn.execute("SELECT count(*) FROM inquiry").fetchone()[0] == 0


def test_t_fr03_01_full_cycle_to_client(conn, business_id, groups, clock):
    first, _ = groups
    inquiry_id = make_card(conn, business_id, first, clock)

    apply_action(conn, business_id, inquiry_id, "start", now_iso=clock.now_iso())
    apply_action(conn, business_id, inquiry_id, "schedule_trial", now_iso=clock.now_iso())
    apply_action(conn, business_id, inquiry_id, "trial_done", now_iso=clock.now_iso())
    apply_action(conn, business_id, inquiry_id, "enroll", now_iso=clock.now_iso())

    with pytest.raises(InquiryError):
        apply_action(conn, business_id, inquiry_id, "client", now_iso=clock.now_iso())
    assert get_inquiry(conn, business_id, inquiry_id)["status"] == "enrolled"

    apply_action(conn, business_id, inquiry_id, "client", payment_confirmed=True,
                 now_iso=clock.now_iso())
    card = get_inquiry(conn, business_id, inquiry_id)
    assert card["status"] == "client"
    assert card["is_client"] == 1
    assert events(conn, inquiry_id) == [
        ("created", None, "new"),
        ("in_progress", "new", "in_progress"),
        ("trial_scheduled", "in_progress", "trial_scheduled"),
        ("trial_done", "trial_scheduled", "trial_done"),
        ("enrolled", "trial_done", "enrolled"),
        ("client", "enrolled", "client"),
    ]


def test_direct_enrollment_skips_trial_event(conn, business_id, groups, clock):
    first, _ = groups
    inquiry_id = make_card(conn, business_id, first, clock)
    apply_action(conn, business_id, inquiry_id, "start", now_iso=clock.now_iso())
    apply_action(conn, business_id, inquiry_id, "enroll", now_iso=clock.now_iso())
    types = [item[0] for item in events(conn, inquiry_id)]
    assert "trial_done" not in types
    assert "trial_scheduled" not in types
    assert types[-1] == "enrolled"


def test_refusal_and_reopen_keep_card_and_history(conn, business_id, groups, clock):
    first, _ = groups
    inquiry_id = make_card(conn, business_id, first, clock)
    created_at = get_inquiry(conn, business_id, inquiry_id)["created_at"]
    apply_action(conn, business_id, inquiry_id, "start", now_iso=clock.now_iso())
    apply_action(conn, business_id, inquiry_id, "refuse", now_iso=clock.now_iso())

    refused = get_inquiry(conn, business_id, inquiry_id)
    assert refused["status"] == "refused"
    with pytest.raises(InquiryError):
        apply_action(conn, business_id, inquiry_id, "start", now_iso=clock.now_iso())

    clock.set(datetime(2026, 12, 1, 6, tzinfo=timezone.utc))
    reopen(conn, business_id, inquiry_id, now_iso=clock.now_iso())

    card = get_inquiry(conn, business_id, inquiry_id)
    assert card["status"] == "in_progress"
    assert card["created_at"] == created_at
    assert events(conn, inquiry_id)[-2:] == [
        ("refused", "in_progress", "refused"),
        ("reopened", "refused", "in_progress"),
    ]
    assert conn.execute("SELECT count(*) FROM inquiry").fetchone()[0] == 1


def test_invalid_transition_is_rejected(conn, business_id, groups, clock):
    first, _ = groups
    inquiry_id = make_card(conn, business_id, first, clock)
    with pytest.raises(InquiryError):
        apply_action(conn, business_id, inquiry_id, "enroll", now_iso=clock.now_iso())
    with pytest.raises(InquiryError):
        apply_action(conn, business_id, inquiry_id, "client", payment_confirmed=True,
                     now_iso=clock.now_iso())
    with pytest.raises(InquiryError):
        apply_action(conn, business_id, inquiry_id, "неизвестное", now_iso=clock.now_iso())
    assert get_inquiry(conn, business_id, inquiry_id)["status"] == "new"
    assert len(events(conn, inquiry_id)) == 1


def test_repeat_action_does_not_duplicate_event(conn, business_id, groups, clock):
    first, _ = groups
    inquiry_id = make_card(conn, business_id, first, clock)
    apply_action(conn, business_id, inquiry_id, "start", now_iso=clock.now_iso())
    with pytest.raises(InquiryError):
        apply_action(conn, business_id, inquiry_id, "start", now_iso=clock.now_iso())
    assert [item[0] for item in events(conn, inquiry_id)] == ["created", "in_progress"]


def test_group_change_before_enrollment_is_kept_in_history(conn, business_id, groups, clock):
    first, second = groups
    inquiry_id = make_card(conn, business_id, first, clock)
    apply_action(conn, business_id, inquiry_id, "start", now_iso=clock.now_iso())

    assert change_group(conn, business_id, inquiry_id, second, now_iso=clock.now_iso()) is True
    assert get_inquiry(conn, business_id, inquiry_id)["group_id"] == second
    assert change_group(conn, business_id, inquiry_id, second, now_iso=clock.now_iso()) is False
    changed = [item for item in history(conn, business_id, inquiry_id) if item["type"] == "group_changed"]
    assert len(changed) == 1
    assert "15:30" in changed[0]["detail"] and "17:00" in changed[0]["detail"]
    assert "1,3" not in changed[0]["detail"]

    apply_action(conn, business_id, inquiry_id, "enroll", now_iso=clock.now_iso())
    with pytest.raises(InquiryError):
        change_group(conn, business_id, inquiry_id, first, now_iso=clock.now_iso())


def test_group_of_another_business_or_closed_group_is_rejected(conn, business_id, groups, clock):
    first, second = groups
    other_owner = create_owner(conn, "Другой профиль", None, clock.now_iso())
    other = create_business(conn, other_owner, "Другой бизнес", "Тестовый город", clock.now_iso())
    other_direction = create_direction(conn, other, name="Другое направление")
    other_group = create_group(
        conn, other, direction_id=other_direction, weekdays="2", start_time="10:00",
        now_iso=clock.now_iso(),
    )
    with pytest.raises(InquiryError):
        make_card(conn, business_id, other_group, clock)
    inquiry_id = make_card(conn, business_id, first, clock)
    with pytest.raises(InquiryError):
        change_group(conn, business_id, inquiry_id, other_group, now_iso=clock.now_iso())

    conn.execute("UPDATE study_group SET status = 'closed' WHERE id = ?", (second,))
    with pytest.raises(InquiryError):
        change_group(conn, business_id, inquiry_id, second, now_iso=clock.now_iso())


def test_foreign_inquiry_is_unavailable(conn, business_id, groups, clock):
    first, _ = groups
    inquiry_id = make_card(conn, business_id, first, clock)
    other_owner = create_owner(conn, "Другой профиль", None, clock.now_iso())
    other = create_business(conn, other_owner, "Другой бизнес", "Тестовый город", clock.now_iso())
    for call in (
        lambda: get_inquiry(conn, other, inquiry_id),
        lambda: history(conn, other, inquiry_id),
        lambda: apply_action(conn, other, inquiry_id, "start", now_iso=clock.now_iso()),
        lambda: change_group(conn, other, inquiry_id, first, now_iso=clock.now_iso()),
        lambda: set_next_action(conn, other, inquiry_id, action_type="Звонок",
                               action_date="2026-12-01", now_iso=clock.now_iso()),
    ):
        with pytest.raises(PermissionError):
            call()
    assert get_inquiry(conn, business_id, inquiry_id)["status"] == "new"
    assert conn.execute("SELECT count(*) FROM inquiry_event").fetchone()[0] == 1


def test_next_action_is_set_and_cleared(conn, business_id, groups, clock):
    first, _ = groups
    inquiry_id = make_card(conn, business_id, first, clock)
    set_next_action(conn, business_id, inquiry_id, action_type="Звонок",
                    action_date="2026-12-01", now_iso=clock.now_iso())
    card = get_inquiry(conn, business_id, inquiry_id)
    assert (card["next_action_type"], card["next_action_date"]) == ("Звонок", "2026-12-01")

    set_next_action(conn, business_id, inquiry_id, action_type="", action_date="",
                    now_iso=clock.now_iso())
    card = get_inquiry(conn, business_id, inquiry_id)
    assert (card["next_action_type"], card["next_action_date"]) == (None, None)

    with pytest.raises(InquiryError):
        set_next_action(conn, business_id, inquiry_id, action_type="", action_date="2026-12-01",
                        now_iso=clock.now_iso())
    with pytest.raises(InquiryError):
        set_next_action(conn, business_id, inquiry_id, action_type="Звонок",
                        action_date="завтра", now_iso=clock.now_iso())



def test_t_fr03_03_unfinished_list_shows_missing_and_overdue_actions(conn, business_id, groups, clock):
    first, _ = groups
    no_action = make_card(conn, business_id, first, clock)
    overdue = make_card(conn, business_id, first, clock,
                        next_action_type="Звонок", next_action_date="2026-11-20")
    future = make_card(conn, business_id, first, clock,
                       next_action_type="Звонок", next_action_date="2026-12-01")
    conn.execute("UPDATE inquiry SET contact_result = 'Дозвонились' WHERE id = ?", (future,))
    finished = make_card(conn, business_id, first, clock)
    apply_action(conn, business_id, finished, "refuse", now_iso=clock.now_iso())

    rows = list_inquiries(conn, business_id)
    assert len(rows) == 4
    assert rows[-1]["id"] == finished

    buckets = unfinished_buckets(rows, clock.today_iso())
    assert [item["id"] for item in buckets["all"]] == [future, overdue, no_action]
    assert [item["id"] for item in buckets["no_next_action"]] == [no_action]
    assert [item["id"] for item in buckets["overdue"]] == [overdue]
    assert [item["id"] for item in buckets["no_contact_result"]] == [overdue, no_action]

    card = describe(rows[0], clock.today_iso())
    assert card["status_label"] == "Новое"
    assert "Учебное направление" in card["group_label"]
    assert card["age_label"] == "5 лет"


def test_t_fr03_04_card_has_no_forbidden_fields(conn, business_id, groups, clock):
    first, _ = groups
    inquiry_id = make_card(conn, business_id, first, clock)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(inquiry)")}
    for forbidden in ("address", "email", "birth_date", "payment_history", "messages", "photo"):
        assert forbidden not in columns
    assert get_inquiry(conn, business_id, inquiry_id)["id"] == inquiry_id
    event_columns = {row["name"] for row in conn.execute("PRAGMA table_info(inquiry_event)")}
    for forbidden in ("parent_name", "parent_contact", "child_name", "text", "amount"):
        assert forbidden not in event_columns

