-- Версия 8 (MES-D197): отметки о наличии внешних документов вместо реестра
-- согласий (MES-D126, MES-D162, MES-D168). Содержимое, версии текстов, пути
-- к файлам и персональные данные не хранятся.

CREATE TABLE consent_mark (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  purpose TEXT NOT NULL
    CHECK (purpose IN ('parent_data','child_data','photo','ads','processing_order')),
  has_document INTEGER NOT NULL DEFAULT 0 CHECK (has_document IN (0,1)),
  marked_at TEXT,
  marked_by TEXT,
  revoked_marked_at TEXT,
  operator_confirmed_at TEXT,
  note TEXT,
  updated_at TEXT NOT NULL,
  UNIQUE (business_id, purpose)
);

CREATE INDEX idx_consent_mark_business ON consent_mark(business_id, purpose);

-- Ответственный за подтверждение согласия на изображение (MES-D122).
ALTER TABLE image_consent ADD COLUMN confirmed_by TEXT;
