-- MES MVP, этап 3: история обращения (MES-D152, FR-03, FR-04).
-- Не редактировать вручную: изменение схемы — новая миграция.
--
-- Событие связано с карточкой внешним ключом и удаляется вместе с ней
-- после формирования обезличенных итогов. Имена, контакты, свободный
-- текст и данные оплаты в историю не копируются.

CREATE TABLE inquiry_event (
  id INTEGER PRIMARY KEY,
  inquiry_id INTEGER NOT NULL REFERENCES inquiry(id) ON DELETE CASCADE,
  type TEXT NOT NULL
    CHECK (type IN ('created','in_progress','trial_scheduled','trial_done',
                    'enrolled','refused','reopened','client',
                    'group_changed','reminder_shown')),
  from_status TEXT
    CHECK (from_status IS NULL OR from_status IN ('new','in_progress','trial_scheduled',
                                                  'trial_done','enrolled','refused','client')),
  to_status TEXT
    CHECK (to_status IS NULL OR to_status IN ('new','in_progress','trial_scheduled',
                                              'trial_done','enrolled','refused','client')),
  from_group_id INTEGER REFERENCES study_group(id) ON DELETE RESTRICT,
  to_group_id INTEGER REFERENCES study_group(id) ON DELETE RESTRICT,
  reminder_no INTEGER CHECK (reminder_no IS NULL OR reminder_no IN (1,2)),
  occurred_at TEXT NOT NULL,
  -- Смена группы фиксируется только парой разных групп.
  CHECK (type <> 'group_changed'
         OR (from_group_id IS NOT NULL AND to_group_id IS NOT NULL
             AND from_group_id <> to_group_id)),
  -- Номер напоминания обязателен только для показа напоминания.
  CHECK (type <> 'reminder_shown' OR reminder_no IS NOT NULL),
  CHECK (type = 'reminder_shown' OR reminder_no IS NULL),
  -- Создание карточки начинается со статуса «Новое».
  CHECK (type <> 'created' OR to_status = 'new')
);

CREATE INDEX idx_inquiry_event_inquiry ON inquiry_event(inquiry_id, occurred_at);
CREATE INDEX idx_inquiry_event_type ON inquiry_event(type, occurred_at);
