-- MES, этап 7 (FR-10): очередь уведомлений, история запусков, история настроек,
-- технические отчёты (MES-D241). Не редактировать вручную: изменение схемы —
-- новая миграция.
--
-- 1. notification: добавляются состояния sending и uncertain, время следующей
--    попытки, безопасный код и текст ошибки. Перечень состояний задан CHECK,
--    поэтому таблица пересоздаётся с переносом всех строк; event_id остаётся
--    UNIQUE (дедупликация), внешний ключ на business сохраняется.
-- 2. job_run: история запусков планировщика (job_state хранит только последнее
--    состояние).
-- 3. setting_change: факт изменения настроек/интеграций без значений.
-- 4. tech_report: сформированные технические отчёты и снимок размера проекта.

CREATE TABLE notification_new (
  id INTEGER PRIMARY KEY,
  business_id INTEGER REFERENCES business(id) ON DELETE CASCADE,
  event_id TEXT NOT NULL UNIQUE,
  type TEXT NOT NULL,
  severity TEXT NOT NULL CHECK (severity IN ('urgent','normal')),
  channel TEXT NOT NULL CHECK (channel IN ('email','telegram')),
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','sending','sent','failed','fallback','uncertain')),
  attempts INTEGER NOT NULL DEFAULT 0,
  last_attempt_at TEXT,
  result TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT,
  next_attempt_at TEXT,
  error_code TEXT,
  last_error TEXT
);

INSERT INTO notification_new (
  id, business_id, event_id, type, severity, channel, payload, status,
  attempts, last_attempt_at, result, created_at, updated_at, next_attempt_at,
  error_code, last_error
)
SELECT
  id, business_id, event_id, type, severity, channel, payload, status,
  attempts, last_attempt_at, result, created_at, created_at, NULL, NULL, NULL
FROM notification;

DROP TABLE notification;

ALTER TABLE notification_new RENAME TO notification;

CREATE INDEX idx_notification_status ON notification(status, created_at);
CREATE INDEX idx_notification_severity ON notification(severity, created_at);

CREATE TABLE job_run (
  id INTEGER PRIMARY KEY,
  job_id TEXT NOT NULL,
  period_start TEXT,
  period_end TEXT,
  planned_at TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  duration_ms INTEGER,
  status TEXT NOT NULL CHECK (status IN ('running','ok','failed','skipped')),
  catch_up INTEGER NOT NULL DEFAULT 0 CHECK (catch_up IN (0,1)),
  error_code TEXT,
  details_json TEXT
);

CREATE INDEX idx_job_run_job ON job_run(job_id, started_at);

CREATE TABLE setting_change (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  scope TEXT NOT NULL,
  key TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('setting','secret','integration')),
  business_id INTEGER
);

CREATE INDEX idx_setting_change_at ON setting_change(at);

CREATE TABLE tech_report (
  id INTEGER PRIMARY KEY,
  period_start TEXT NOT NULL,
  period_end TEXT NOT NULL,
  generated_at TEXT NOT NULL,
  catch_up INTEGER NOT NULL DEFAULT 0 CHECK (catch_up IN (0,1)),
  body TEXT NOT NULL,
  project_size_bytes INTEGER,
  size_details_json TEXT,
  email_status TEXT NOT NULL DEFAULT 'disabled'
    CHECK (email_status IN ('disabled','queued','sent','failed','uncertain')),
  email_at TEXT,
  email_error TEXT,
  expires_at TEXT NOT NULL,
  UNIQUE (period_start, period_end)
);

CREATE INDEX idx_tech_report_generated ON tech_report(generated_at);
