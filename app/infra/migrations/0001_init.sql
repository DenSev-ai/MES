-- MES MVP: схема БД (сгенерировано из ARCHITECTURE.md, MES-D113)
-- Не редактировать вручную: изменение схемы — новая миграция.

PRAGMA foreign_keys = ON;

CREATE TABLE owner (
  id INTEGER PRIMARY KEY,
  display_name TEXT NOT NULL,
  contact TEXT,                          -- LOCAL_ONLY
  created_at TEXT NOT NULL
);

CREATE TABLE business (
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES owner(id) ON DELETE RESTRICT,
  name TEXT NOT NULL,
  city TEXT NOT NULL,
  activity TEXT,
  consent_scheme TEXT NOT NULL DEFAULT 'consent'
    CHECK (consent_scheme IN ('consent','mixed')),
  retention_days INTEGER NOT NULL CHECK (retention_days BETWEEN 1 AND 3650),
  rkn_notice_confirmed_at TEXT,
  rkn_notice_ref TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE direction (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  age_group TEXT,
  lesson_format TEXT,
  price_rub INTEGER CHECK (price_rub IS NULL OR price_rub >= 0),
  note TEXT,
  UNIQUE (business_id, name, age_group)
);

CREATE TABLE study_group (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  direction_id INTEGER NOT NULL REFERENCES direction(id) ON DELETE RESTRICT,
  weekdays TEXT NOT NULL,                -- '1,3'; 1 = понедельник
  start_time TEXT NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
  capacity INTEGER CHECK (capacity IS NULL OR capacity > 0),
  enrolled INTEGER CHECK (enrolled IS NULL OR enrolled >= 0),
  free_seats INTEGER CHECK (free_seats IS NULL OR free_seats >= 0),
  data_state TEXT NOT NULL DEFAULT 'unknown'
    CHECK (data_state IN ('actual','unknown')),
  status TEXT NOT NULL DEFAULT 'active'
    CHECK (status IN ('active','recruiting','closed')),
  note TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE occupancy_snapshot (
  id INTEGER PRIMARY KEY,
  group_id INTEGER NOT NULL REFERENCES study_group(id) ON DELETE CASCADE,
  enrolled INTEGER,
  free_seats INTEGER,
  capacity INTEGER,
  captured_at TEXT NOT NULL,
  is_baseline INTEGER NOT NULL DEFAULT 0 CHECK (is_baseline IN (0,1)),
  source TEXT NOT NULL CHECK (source IN ('manual','baseline'))
);

CREATE TABLE metric_target (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  code TEXT NOT NULL CHECK (code IN ('seats_gain_other','chinese_fill_pct')),
  baseline_value NUMERIC,
  baseline_at TEXT,
  target_value NUMERIC NOT NULL,
  due_months INTEGER NOT NULL CHECK (due_months > 0),
  launch_date TEXT,
  status TEXT NOT NULL DEFAULT 'planned'
    CHECK (status IN ('planned','active','met','missed','no_data')),
  note TEXT,
  UNIQUE (business_id, code)
);
CREATE TABLE inquiry (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  group_id INTEGER NOT NULL REFERENCES study_group(id) ON DELETE RESTRICT,
  source TEXT,
  parent_name TEXT, parent_contact TEXT,        -- LOCAL_ONLY
  child_name TEXT, child_age INTEGER,           -- LOCAL_ONLY
  status TEXT NOT NULL DEFAULT 'new'
    CHECK (status IN ('new','in_progress','trial_scheduled','trial_done','enrolled','refused','client')),
  contact_result TEXT,
  next_action_type TEXT,
  next_action_date TEXT,
  is_client INTEGER NOT NULL DEFAULT 0 CHECK (is_client IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_contact_at TEXT
);

CREATE TABLE contact_attempt (
  id INTEGER PRIMARY KEY,
  inquiry_id INTEGER NOT NULL REFERENCES inquiry(id) ON DELETE CASCADE,
  channel TEXT NOT NULL CHECK (channel IN ('phone','whatsapp','telegram')),
  prepared_text TEXT,
  approved_at TEXT,
  approval_cancelled_at TEXT,
  executed_at TEXT,
  result TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE consent_text (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  purpose TEXT NOT NULL CHECK (purpose IN ('parent_data','child_data','ads_channel')),
  version TEXT NOT NULL,
  body TEXT NOT NULL,
  approved_by_owner_at TEXT,
  created_at TEXT NOT NULL,
  UNIQUE (business_id, purpose, version)
);

CREATE TABLE consent (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  text_id INTEGER NOT NULL REFERENCES consent_text(id) ON DELETE RESTRICT,
  purpose TEXT NOT NULL CHECK (purpose IN ('parent_data','child_data','ads_channel')),
  channel TEXT,
  parent_name TEXT, parent_contact TEXT, child_name TEXT,   -- LOCAL_ONLY
  form TEXT NOT NULL DEFAULT 'electronic' CHECK (form IN ('electronic')),
  confirmation_method TEXT,
  given_at TEXT NOT NULL,
  revoked_at TEXT,
  last_activity_at TEXT
);

CREATE TABLE image_consent (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  group_id INTEGER REFERENCES study_group(id) ON DELETE SET NULL,
  child_ref TEXT,
  confirmed INTEGER NOT NULL CHECK (confirmed IN (0,1)),
  basis TEXT,
  confirmed_at TEXT,
  note TEXT
);

CREATE TABLE photo (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  group_id INTEGER REFERENCES study_group(id) ON DELETE SET NULL,
  file_path TEXT NOT NULL,
  mime_type TEXT,
  size_bytes INTEGER,
  image_consent_id INTEGER REFERENCES image_consent(id) ON DELETE RESTRICT,
  created_at TEXT NOT NULL
);

CREATE TABLE material (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  channel TEXT,
  content TEXT,
  file_path TEXT,
  ai_generated INTEGER NOT NULL DEFAULT 0 CHECK (ai_generated IN (0,1)),
  ai_model TEXT,
  status TEXT NOT NULL DEFAULT 'draft'
    CHECK (status IN ('draft','approved','used','archived')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE approval_package (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  channel TEXT NOT NULL,
  audience TEXT,
  target_group_id INTEGER REFERENCES study_group(id) ON DELETE SET NULL,
  period_start TEXT NOT NULL,
  period_end TEXT NOT NULL,
  paid_placement INTEGER NOT NULL DEFAULT 0 CHECK (paid_placement IN (0,1)),
  status TEXT NOT NULL DEFAULT 'draft'
    CHECK (status IN ('draft','active','revoked','expired')),
  approved_at TEXT,
  revoked_at TEXT,
  created_at TEXT NOT NULL,
  CHECK (period_end >= period_start)
);

CREATE TABLE approval_item (
  package_id INTEGER NOT NULL REFERENCES approval_package(id) ON DELETE CASCADE,
  material_id INTEGER NOT NULL REFERENCES material(id) ON DELETE CASCADE,
  PRIMARY KEY (package_id, material_id)
);

CREATE TABLE market_observation (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  source_url TEXT NOT NULL,
  retrieved_at TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('competitor','market')),
  description TEXT NOT NULL,
  significance TEXT CHECK (significance IN ('low','medium','high')),
  conclusion TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE market_report (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('weekly','monthly')),
  period_start TEXT NOT NULL,
  period_end TEXT NOT NULL,
  generated_at TEXT NOT NULL,
  file_path TEXT,
  status TEXT NOT NULL DEFAULT 'complete'
    CHECK (status IN ('partial','complete'))
);

CREATE TABLE research_usage (
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  week_start TEXT NOT NULL,
  sources_used INTEGER NOT NULL DEFAULT 0,
  queries_used INTEGER NOT NULL DEFAULT 0,
  minutes_used INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (business_id, week_start)
);

CREATE TABLE anonymized_aggregate (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  period_start TEXT NOT NULL,
  period_end TEXT NOT NULL,
  metric TEXT NOT NULL,
  dimension_json TEXT,
  value NUMERIC NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE (business_id, period_start, period_end, metric, dimension_json)
);
CREATE TABLE ai_operation (
  id INTEGER PRIMARY KEY,
  business_id INTEGER REFERENCES business(id) ON DELETE SET NULL,
  role TEXT NOT NULL CHECK (role IN ('generation','analysis')),
  model TEXT NOT NULL,
  prompt_version TEXT,
  purpose TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  tokens_in INTEGER,
  tokens_out INTEGER,
  cost_usd NUMERIC CHECK (cost_usd IS NULL OR cost_usd >= 0),
  result_status TEXT NOT NULL
    CHECK (result_status IN ('ok','error','blocked_pii','limit')),
  error_code TEXT
);

CREATE TABLE ai_budget_usage (
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  month TEXT NOT NULL CHECK (month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'),
  spent_usd NUMERIC NOT NULL DEFAULT 0 CHECK (spent_usd >= 0),
  PRIMARY KEY (business_id, month)
);

CREATE TABLE notification (
  id INTEGER PRIMARY KEY,
  business_id INTEGER REFERENCES business(id) ON DELETE CASCADE,
  event_id TEXT NOT NULL UNIQUE,
  type TEXT NOT NULL,
  severity TEXT NOT NULL CHECK (severity IN ('urgent','normal')),
  channel TEXT NOT NULL CHECK (channel IN ('email','telegram')),
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','sent','failed','fallback')),
  attempts INTEGER NOT NULL DEFAULT 0,
  last_attempt_at TEXT,
  result TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE backup_log (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  kind TEXT NOT NULL
    CHECK (kind IN ('daily','monthly','manual','skipped_no_changes','skipped_no_disk','error')),
  changes_detected INTEGER NOT NULL DEFAULT 0 CHECK (changes_detected IN (0,1)),
  archive_path TEXT,
  size_bytes INTEGER,
  verify_result TEXT,
  verify_at TEXT
);

CREATE TABLE deletion_log (
  id INTEGER PRIMARY KEY,
  business_id INTEGER REFERENCES business(id) ON DELETE SET NULL,
  category TEXT NOT NULL,
  record_count INTEGER NOT NULL CHECK (record_count >= 0),
  basis TEXT NOT NULL,
  method TEXT NOT NULL,
  deleted_at TEXT NOT NULL
);

CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  business_id INTEGER REFERENCES business(id) ON DELETE SET NULL,
  os_user TEXT NOT NULL,
  action TEXT NOT NULL,
  entity TEXT,
  entity_id TEXT,
  result TEXT NOT NULL
);

CREATE TABLE tech_log (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  level TEXT NOT NULL CHECK (level IN ('info','warning','error')),
  module TEXT NOT NULL,
  code TEXT NOT NULL,
  message TEXT NOT NULL,
  details_json TEXT
);

CREATE TABLE job_state (
  job_id TEXT PRIMARY KEY,
  last_success_at TEXT,
  last_planned_at TEXT,
  last_status TEXT,
  catch_up INTEGER NOT NULL DEFAULT 0 CHECK (catch_up IN (0,1))
);

CREATE TABLE setting (
  business_id INTEGER NOT NULL DEFAULT 0,      -- 0 = глобальная настройка
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (business_id, key)
);

CREATE TABLE stage_log (
  id INTEGER PRIMARY KEY,
  stage TEXT NOT NULL,
  demonstrated_at TEXT NOT NULL,
  scope TEXT NOT NULL,
  remarks TEXT,
  next_steps TEXT
);
CREATE INDEX idx_group_business ON study_group(business_id);
CREATE INDEX idx_occupancy_group ON occupancy_snapshot(group_id, captured_at);
CREATE INDEX idx_inquiry_business_status ON inquiry(business_id, status);
CREATE INDEX idx_inquiry_last_contact ON inquiry(business_id, last_contact_at);
CREATE INDEX idx_contact_inquiry ON contact_attempt(inquiry_id);
CREATE INDEX idx_consent_lookup ON consent(business_id, purpose, channel, revoked_at);
CREATE INDEX idx_ai_operation_month ON ai_operation(started_at);
CREATE INDEX idx_notification_status ON notification(status, created_at);
CREATE INDEX idx_market_obs_business ON market_observation(business_id, retrieved_at);
CREATE INDEX idx_tech_log_at ON tech_log(at);
CREATE INDEX idx_audit_log_at ON audit_log(at);

CREATE VIEW v_group_fill AS
SELECT g.id AS group_id,
       g.business_id,
       d.name AS direction,
       g.capacity,
       g.enrolled,
       g.free_seats,
       g.data_state,
       CASE WHEN g.data_state = 'actual' AND g.capacity > 0 AND g.enrolled IS NOT NULL
            THEN ROUND(100.0 * g.enrolled / g.capacity, 1)
       END AS fill_pct
FROM study_group g
JOIN direction d ON d.id = g.direction_id;
