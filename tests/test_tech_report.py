"""T-FR10-03: еженедельный технический отчёт и снимки размера (MES-D055, MES-D241)."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from app.infra.clock import MSK
from app.infra.logging import Journal
from app.services import job_runs, tech_report


def test_week_period_is_previous_full_week(clock):
    moment = datetime(2026, 11, 30, 9, 0, tzinfo=MSK)  # понедельник
    assert tech_report.week_period(moment) == (date(2026, 11, 23), date(2026, 11, 29))
    sunday = datetime(2026, 11, 29, 23, 30, tzinfo=MSK)
    assert tech_report.week_period(sunday) == (date(2026, 11, 16), date(2026, 11, 22))


def test_period_range_covers_moscow_midnight():
    start_iso, end_iso = tech_report.period_iso_range(date(2026, 11, 23), date(2026, 11, 29))
    assert start_iso == "2026-11-22T21:00:00+00:00"
    assert end_iso == "2026-11-29T21:00:00+00:00"


def test_report_contains_all_sections_and_is_stored_without_email(
    conn, settings, journal, clock
):
    report_id, created = tech_report.generate(conn, settings, journal, clock)
    assert created is True
    row = tech_report.get_report(conn, report_id)
    body = str(row["body"])

    assert row["period_start"] == "2026-11-09"
    assert row["period_end"] == "2026-11-15"
    assert row["catch_up"] == 0
    assert row["email_status"] == "disabled"
    assert tech_report.email_status_label("disabled").startswith("не отправлен")

    for title in (
        "1. Плановые задачи",
        "2. Ошибки и сбои",
        "3. Очередь уведомлений",
        "4. Состояние модулей",
        "5. Изменения настроек и интеграций",
        "6. Технический журнал",
        "7. Размер данных",
        "8. Целостность базы данных",
        "9. Резервные копии",
        "10. Расходы ИИ",
    ):
        assert title in body
    assert "integrity_check): ok" in body
    assert "нет предыдущего замера" in body
    assert "МБ" in body
    assert "ddnsev@" not in body
    assert "smtp_password" not in body

    expires = datetime.fromisoformat(str(row["expires_at"]))
    generated = datetime.fromisoformat(str(row["generated_at"]))
    assert (expires - generated).days == tech_report.KEEP_DAYS == 15


def test_repeat_generation_does_not_create_duplicate(conn, settings, journal, clock):
    first_id, created = tech_report.generate(conn, settings, journal, clock)
    second_id, again = tech_report.generate(conn, settings, journal, clock)
    assert created is True and again is False
    assert first_id == second_id
    assert conn.execute("SELECT count(*) FROM tech_report").fetchone()[0] == 1


def test_second_report_shows_size_delta(conn, settings, journal, clock):
    tech_report.generate(conn, settings, journal, clock)
    report_id, _ = tech_report.generate(
        conn, settings, journal, clock,
        period_start=date(2026, 11, 16), period_end=date(2026, 11, 22),
    )
    body = str(tech_report.get_report(conn, report_id)["body"])
    assert "нет предыдущего замера" not in body
    assert "Изменение размера:" in body


def test_report_with_email_channel_disabled_is_still_available(conn, settings, journal, clock):
    report_id, _ = tech_report.generate(conn, settings, journal, clock)
    row = tech_report.get_report(conn, report_id)
    assert row["email_status"] == "disabled"
    assert str(row["body"]).strip()
    assert "Категории (каждый файл учтён один раз)" in str(row["body"])


def test_catch_up_covers_all_missed_periods(conn, settings, journal, clock):
    start, end = tech_report.catch_up_period(conn, clock.now_msk())
    assert (start, end) == (date(2026, 11, 9), date(2026, 11, 15))

    tech_report.generate(conn, settings, journal, clock, period_start=start, period_end=end)
    clock.set(datetime(2026, 12, 14, 9, 0, tzinfo=MSK))  # понедельник через две недели
    start2, end2 = tech_report.catch_up_period(conn, clock.now_msk())
    assert start2 == date(2026, 11, 16)
    assert end2 == date(2026, 12, 13)

    report_id, created = tech_report.generate(
        conn, settings, journal, clock, catch_up=True,
        period_start=start2, period_end=end2,
    )
    assert created is True
    row = tech_report.get_report(conn, report_id)
    assert row["catch_up"] == 1
    assert "догоняющий" in str(row["body"])


def test_purge_keeps_recent_reports_and_technical_logs(conn, settings, journal, clock):
    logs_file = settings.logs_dir / "mes.log"
    journal.tech("info", "MOD-JOURNAL", "test.event", "Событие журнала")
    before_logs = logs_file.read_text(encoding="utf-8")

    report_id, _ = tech_report.generate(conn, settings, journal, clock)
    conn.execute(
        "UPDATE tech_report SET expires_at = ? WHERE id = ?",
        ("2026-01-01T00:00:00+00:00", report_id),
    )
    fresh_id, _ = tech_report.generate(
        conn, settings, journal, clock,
        period_start=date(2026, 11, 16), period_end=date(2026, 11, 22),
    )
    removed = tech_report.purge_expired(conn, clock, journal)
    assert removed == 1
    remaining = [row["id"] for row in conn.execute("SELECT id FROM tech_report")]
    assert remaining == [fresh_id]
    # Исходные журналы не сокращаются: файл на месте и содержит прежние записи.
    assert logs_file.exists()
    assert before_logs in logs_file.read_text(encoding="utf-8")


def test_report_schedule_defaults_and_override(conn, clock):
    from app.services.business import set_setting
    from app.services import notify

    assert tech_report.report_schedule(conn) == ("mon", 11, 0)
    set_setting(conn, tech_report.SETTING_WEEKDAY, "fri", clock.now_iso())
    set_setting(conn, tech_report.SETTING_HOUR, "7", clock.now_iso())
    assert tech_report.report_schedule(conn) == ("fri", 7, 0)
    set_setting(conn, tech_report.SETTING_HOUR, "77", clock.now_iso())
    assert tech_report.report_schedule(conn)[1] == 11
    assert notify.SETTING_EMAIL_ENABLED == "notify.email.enabled"


def test_job_run_history_records_status_duration_and_catch_up(conn, clock):
    run_id = job_runs.start_run(
        conn, "job.test", clock, planned_at=clock.now_iso(), catch_up=True,
        period_start="2026-11-16", period_end="2026-11-22",
    )
    clock.set(clock.now_utc() + timedelta(seconds=5))
    job_runs.finish_run(conn, run_id, job_runs.STATUS_FAILED, clock, error_code="RuntimeError")

    row = conn.execute("SELECT * FROM job_run WHERE id = ?", (run_id,)).fetchone()
    assert row["job_id"] == "job.test"
    assert row["status"] == "failed"
    assert row["catch_up"] == 1
    assert row["duration_ms"] == 5000
    assert row["error_code"] == "RuntimeError"
    assert row["period_start"] == "2026-11-16"

    start_iso, end_iso = tech_report.period_iso_range(date(2026, 11, 16), date(2026, 11, 22))
    assert [r["job_id"] for r in job_runs.runs_for_period(conn, start_iso, end_iso)] == ["job.test"]


def test_settings_change_is_recorded_without_values(conn, clock):
    job_runs.record_setting_change(
        conn, scope="MOD-NOTIFY", key="notify.email.enabled", at=clock.now_iso()
    )
    row = conn.execute("SELECT * FROM setting_change").fetchone()
    assert row["key"] == "notify.email.enabled"
    assert row["kind"] == "setting"
    columns = {item[1] for item in conn.execute("PRAGMA table_info(setting_change)")}
    assert "value" not in columns and "old_value" not in columns and "new_value" not in columns


def test_project_size_categories_do_not_double_count(settings):
    from app.infra.project_size import CATEGORIES, measure_project

    measurement = measure_project(settings)
    categories = measurement["categories"]
    assert set(categories) == set(CATEGORIES)
    assert int(measurement["total_bytes"]) == sum(int(value) for value in categories.values())
    assert int(measurement["total_bytes"]) > 0


def test_size_report_first_measurement_and_partial_result():
    from app.infra.project_size import format_report

    lines = format_report(
        {"total_bytes": 2 * 1024 * 1024, "categories": {"db": 1024 * 1024}, "partial": False},
        None,
    )
    assert lines[0] == "Размер каталога проекта: 2.0 МБ"
    assert lines[1] == "Изменение размера: нет предыдущего замера"

    partial = format_report(
        {"total_bytes": 3 * 1024 * 1024, "categories": {}, "partial": True, "unreadable": 2},
        1024 * 1024,
    )
    assert "частично" in partial[0]
    assert partial[1].startswith("Изменение размера: +2.0 МБ")


def test_journal_rotation_at_five_megabytes(conn, settings, clock):
    from app.infra.log_rotation import MAX_LOG_BYTES

    logs_dir = settings.logs_dir
    (logs_dir / "mes.log").write_bytes(b"x" * MAX_LOG_BYTES)
    (logs_dir / "other.txt").write_text("не трогать", encoding="utf-8")

    Journal(conn, logs_dir, clock).tech("info", "MOD-JOURNAL", "rotation.check", "Запись после ротации")

    rotated = [path for path in logs_dir.glob("mes-*.log")]
    assert len(rotated) == 1
    assert rotated[0].stat().st_size == MAX_LOG_BYTES
    assert (logs_dir / "other.txt").read_text(encoding="utf-8") == "не трогать"
    active = (logs_dir / "mes.log").read_text(encoding="utf-8")
    assert "Запись после ротации" in active
    # Имя ротированного файла содержит дату и время и не маскируется.
    assert len(rotated[0].stem.split("-")) >= 3


def test_old_rotated_logs_are_purged(settings, clock):
    import os

    from app.infra.log_rotation import purge_old_logs

    logs_dir = settings.logs_dir
    old = logs_dir / "mes-20200101-000000.log"
    old.write_text("старый", encoding="utf-8")
    stamp = clock.now_utc().timestamp() - 40 * 86400
    os.utime(old, (stamp, stamp))
    fresh = logs_dir / "mes.log"
    fresh.write_text("активный", encoding="utf-8")

    removed = purge_old_logs(logs_dir, clock)
    assert removed == ["mes-20200101-000000.log"]
    assert not old.exists()
    assert fresh.exists()
