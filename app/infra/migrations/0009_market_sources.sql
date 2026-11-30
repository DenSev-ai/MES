-- MES MVP, этап 6: источники мониторинга и снимки страниц (MES-D213, MES-D215).
-- Не редактировать вручную: изменение схемы — новая миграция.
--
-- Источники: предложенные (suggested), активные (active), приостановленные
-- (paused) и отклонённые (rejected). Постоянным источник становится только
-- после согласия пользователя (MES-D213).
-- Снимки хранят очищенный текст и хэш; сырой HTML не сохраняется (MES-D223).

CREATE TABLE market_source (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  url TEXT NOT NULL,
  url_clean TEXT NOT NULL,
  domain TEXT NOT NULL,
  label TEXT,
  status TEXT NOT NULL DEFAULT 'suggested'
    CHECK (status IN ('suggested','active','paused','rejected')),
  origin TEXT NOT NULL DEFAULT 'operator'
    CHECK (origin IN ('operator','discovery')),
  approved_at TEXT,
  last_checked_at TEXT,
  last_status TEXT
    CHECK (last_status IS NULL OR last_status IN ('ok','unavailable','blocked','unknown')),
  last_error TEXT,
  created_at TEXT NOT NULL,
  UNIQUE (business_id, url_clean)
);

CREATE INDEX idx_market_source_status ON market_source(business_id, status);
CREATE INDEX idx_market_source_domain ON market_source(business_id, domain);

CREATE TABLE market_snapshot (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  source_id INTEGER NOT NULL REFERENCES market_source(id) ON DELETE CASCADE,
  url_clean TEXT NOT NULL,
  fetched_at TEXT NOT NULL,
  http_status INTEGER,
  content_hash TEXT,
  clean_text TEXT NOT NULL,
  text_length INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE INDEX idx_market_snapshot_source_time ON market_snapshot(source_id, fetched_at);

ALTER TABLE market_observation
  ADD COLUMN source_id INTEGER REFERENCES market_source(id) ON DELETE SET NULL;
ALTER TABLE market_observation
  ADD COLUMN change_kind TEXT
    CHECK (change_kind IS NULL OR change_kind IN ('new','changed','unavailable'));

ALTER TABLE market_report ADD COLUMN body TEXT;
ALTER TABLE market_report ADD COLUMN catch_up INTEGER NOT NULL DEFAULT 0
  CHECK (catch_up IN (0,1));
ALTER TABLE market_report ADD COLUMN notes TEXT;

CREATE INDEX idx_market_report_kind ON market_report(business_id, kind, period_start);
