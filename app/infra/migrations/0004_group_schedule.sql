-- MES MVP, FR-01: расписание группы по дням недели (MES-D157).
-- Не редактировать вручную: изменение схемы — новая миграция.
--
-- Раньше у группы было одно время на все выбранные дни. Теперь для
-- каждого дня недели хранится своё время. Старые колонки study_group
-- (weekdays, start_time) сохраняются как совместимое представление:
-- дни и время первого дня, их синхронизирует сервис групп.

CREATE TABLE study_group_schedule (
  group_id INTEGER NOT NULL REFERENCES study_group(id) ON DELETE CASCADE,
  weekday INTEGER NOT NULL CHECK (weekday BETWEEN 1 AND 7),
  start_time TEXT NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
  PRIMARY KEY (group_id, weekday)
);

-- Перенос существующих групп: прежнее время на каждый выбранный день.
WITH days(weekday) AS (
  SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4
  UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7
)
INSERT INTO study_group_schedule (group_id, weekday, start_time)
SELECT g.id, d.weekday, g.start_time
FROM study_group g
JOIN days d ON instr(',' || g.weekdays || ',', ',' || d.weekday || ',') > 0;
