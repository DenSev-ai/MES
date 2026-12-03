"""T-FR10-07: хранение истории `job_run` — 15 календарных дней (MES-D242).

Проверяются границы срока (младше, ровно 15 дней, старше), идемпотентность,
отсутствие влияния на другие таблицы и запуск очистки в существующем процессе
MES после догоняющих задач. Рабочая база и рабочие журналы не используются.
"""

from __future__ import annotations

from datetime import date, timedelta

from app.services import job_runs, notify, tech_report


def _iso(clock, delta: timedelta) -> str:
    return (clock.now_utc() + delta).isoformat(timespec="seconds")


def _insert_run(conn, started_at: str, job_id: str = "job.test") -> None:
    conn.execute(
        "INSERT INTO job_run (job_id, started_at, status) VALUES (?,?,'ok')",
        (job_id, started_at),
    )


def _job_ids(conn) -> list[str]:
    return [row["job_id"] for row in conn.execute("SELECT job_id FROM job_run ORDER BY job_id")]


def test_history_keeps_exactly_fifteen_days(conn, clock, journal):
    _insert_run(conn, _iso(clock, timedelta(days=-15, seconds=-1)), "job.older")
    _insert_run(conn, _iso(clock, timedelta(days=-15)), "job.boundary")
    _insert_run(conn, _iso(clock, timedelta(days=-14)), "job.recent")

    removed = job_runs.purge_expired(conn, clock, journal)

    assert removed == 1
    assert _job_ids(conn) == ["job.boundary", "job.recent"]


def test_cutoff_is_utc_and_fifteen_days(clock):
    cutoff = job_runs.retention_cutoff(clock)
    assert cutoff == (clock.now_utc() - timedelta(days=15)).isoformat(timespec="seconds")
    assert cutoff.endswith("+00:00")
    assert job_runs.KEEP_DAYS == 15


def test_purge_is_idempotent(conn, clock, journal):
    _insert_run(conn, _iso(clock, timedelta(days=-30)))
    assert job_runs.purge_expired(conn, clock, journal) == 1
    assert job_runs.purge_expired(conn, clock, journal) == 0
    assert _job_ids(conn) == []


def test_other_tables_are_not_touched(conn, settings, clock, journal):
    _insert_run(conn, _iso(clock, timedelta(days=-40)))
    notify.enqueue(
        conn,
        event_id="event-old",
        type="test.event",
        severity="normal",
        channel="email",
        payload={"subject": "Тема", "text": "Текст"},
        now_iso=clock.now_iso(),
    )
    journal.tech("info", "MOD-JOURNAL", "retention.check", "Запись технического журнала")
    report_id, _ = tech_report.generate(conn, settings, journal, clock)
    businesses = conn.execute("SELECT count(*) FROM business").fetchone()[0]

    job_runs.purge_expired(conn, clock, journal)

    assert _job_ids(conn) == []
    assert conn.execute("SELECT count(*) FROM notification").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM tech_log WHERE code = 'retention.check'").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM tech_report").fetchone()[0] == 1
    assert tech_report.get_report(conn, report_id)["id"] == report_id
    assert conn.execute("SELECT count(*) FROM business").fetchone()[0] == businesses


def test_daily_retention_job_purges_history(settings, conn, clock, journal):
    from app import scheduler

    _insert_run(conn, _iso(clock, timedelta(days=-20)), "job.old")
    scheduler._run_retention(settings, clock)

    assert conn.execute("SELECT count(*) FROM job_run WHERE job_id = 'job.old'").fetchone()[0] == 0
    # Сама задача очистки осталась в истории: собственный запуск не удаляется.
    assert conn.execute(
        "SELECT count(*) FROM job_run WHERE job_id = 'job.retention.daily'"
    ).fetchone()[0] == 1


# --- отчёт помечает недоступную детализацию -------------------------------


def test_report_marks_details_older_than_retention_as_unavailable(
    conn, settings, journal, clock
):
    report_id, created = tech_report.generate(
        conn, settings, journal, clock,
        catch_up=True, period_start=date(2026, 10, 1), period_end=date(2026, 11, 8),
    )
    assert created is True
    body = str(tech_report.get_report(conn, report_id)["body"])
    assert "Детализация до 2026-11-07 недоступна" in body
    assert "15 календарных дней" in body
    assert "не восстанавливаются" in body


def test_report_within_retention_has_no_unavailable_notice(
    conn, settings, journal, clock
):
    report_id, _ = tech_report.generate(conn, settings, journal, clock)
    body = str(tech_report.get_report(conn, report_id)["body"])
    assert "Детализация до" not in body
    assert "недоступна" not in body


def test_report_retention_is_independent_of_job_run_retention(
    conn, settings, journal, clock
):
    assert tech_report.KEEP_DAYS == 15
    assert job_runs.KEEP_DAYS == 15
    report_id, _ = tech_report.generate(conn, settings, journal, clock)
    row = tech_report.get_report(conn, report_id)
    expires = row["expires_at"]
    # Очистка истории запусков не удаляет сформированные отчёты.
    _insert_run(conn, _iso(clock, timedelta(days=-30)))
    job_runs.purge_expired(conn, clock, journal)
    assert tech_report.get_report(conn, report_id)["expires_at"] == expires
