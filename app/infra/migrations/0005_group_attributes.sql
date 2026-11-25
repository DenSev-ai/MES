-- MES MVP, FR-01: возраст, формат занятий и цена переходят к группе (MES-D158).
-- Не редактировать вручную: изменение схемы — новая миграция.
--
-- Раньше признаки хранились у направления и были общими для всех его групп.
-- Теперь их задаёт и корректирует оператор на уровне группы. Существующие
-- значения копируются из направления в каждую его группу.
-- Прежние колонки direction.age_group/lesson_format/price_rub оставлены для
-- совместимости схемы, очищаются и кодом больше не используются.

ALTER TABLE study_group ADD COLUMN age_group TEXT;
ALTER TABLE study_group ADD COLUMN lesson_format TEXT;
ALTER TABLE study_group ADD COLUMN price_rub INTEGER
  CHECK (price_rub IS NULL OR price_rub >= 0);

UPDATE study_group SET
  age_group = (SELECT d.age_group FROM direction d WHERE d.id = study_group.direction_id),
  lesson_format = (SELECT d.lesson_format FROM direction d WHERE d.id = study_group.direction_id),
  price_rub = (SELECT d.price_rub FROM direction d WHERE d.id = study_group.direction_id);

-- Признаки ушли в группы, поэтому направления с одинаковым названием
-- в одном бизнесе больше не различаются. Группы переносятся к самому
-- раннему направлению, лишние направления без групп удаляются.
UPDATE study_group SET direction_id = (
  SELECT min(d2.id)
  FROM direction d1
  JOIN direction d2 ON d2.business_id = d1.business_id AND d2.name = d1.name
  WHERE d1.id = study_group.direction_id
);

DELETE FROM direction
WHERE id NOT IN (SELECT direction_id FROM study_group)
  AND EXISTS (
    SELECT 1 FROM direction d2
    WHERE d2.business_id = direction.business_id
      AND d2.name = direction.name
      AND d2.id < direction.id
  );

UPDATE direction SET age_group = NULL, lesson_format = NULL, price_rub = NULL;
