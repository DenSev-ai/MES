-- Этап 4, подэтап 4.1 «Материалы и пакеты» (FR-05, MES-D134, MES-D080).
-- Таблицы material, approval_package и approval_item созданы в версии 1;
-- здесь добавляются название материала, отдельное согласование платного
-- размещения и запись о ручной публикации. Автоисполнение не вводится.

ALTER TABLE material ADD COLUMN title TEXT;

ALTER TABLE approval_package ADD COLUMN paid_approved_at TEXT;

CREATE TABLE material_publication (
  id INTEGER PRIMARY KEY,
  material_id INTEGER NOT NULL REFERENCES material(id) ON DELETE CASCADE,
  package_id INTEGER REFERENCES approval_package(id) ON DELETE SET NULL,
  channel TEXT NOT NULL,
  published_on TEXT NOT NULL
    CHECK (published_on GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  published_time TEXT
    CHECK (published_time IS NULL OR published_time GLOB '[0-2][0-9]:[0-5][0-9]'),
  note TEXT,
  created_at TEXT NOT NULL
);

CREATE INDEX idx_material_business ON material(business_id);
CREATE INDEX idx_material_publication ON material_publication(material_id, published_on);
CREATE INDEX idx_approval_package_business ON approval_package(business_id, status);
CREATE INDEX idx_approval_item_material ON approval_item(material_id);
