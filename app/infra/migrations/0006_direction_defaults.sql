-- MES MVP, FR-01: признаки направления как значения по умолчанию (MES-D159).
-- Не редактировать вручную: изменение схемы — новая миграция.
--
-- Направление снова задаёт возраст, формат и цену для своих групп.
-- Группа наследует их, пока её собственные поля не заполнены; заполненные
-- поля группы главнее. Миграция 0005 перенесла значения в группы и очистила
-- направление, поэтому здесь восстанавливаем значения направления из его
-- групп: берётся первое непустое значение группы. Уже заполненные поля
-- направления не перезаписываются.

UPDATE direction SET
  age_group = COALESCE(
    age_group,
    (SELECT g.age_group FROM study_group g
      WHERE g.direction_id = direction.id AND g.age_group IS NOT NULL
      ORDER BY g.id LIMIT 1)
  ),
  lesson_format = COALESCE(
    lesson_format,
    (SELECT g.lesson_format FROM study_group g
      WHERE g.direction_id = direction.id AND g.lesson_format IS NOT NULL
      ORDER BY g.id LIMIT 1)
  ),
  price_rub = COALESCE(
    price_rub,
    (SELECT g.price_rub FROM study_group g
      WHERE g.direction_id = direction.id AND g.price_rub IS NOT NULL
      ORDER BY g.id LIMIT 1)
  );
