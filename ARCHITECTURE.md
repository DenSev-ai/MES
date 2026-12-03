# ARCHITECTURE — MES (MVP)

**Статус:** согласована 2026-11-22 (MES-D113) как основание этапов 1–7. Подготовлена 2026-11-22 на базе согласованной `SPECIFICATION.md` (MES-D112), решений `docs/DECISIONS.md` (по MES-D113), правового скрининга `docs/LEGAL_CHECK.md` и мер `docs/PERSONAL_DATA_PROTECTION.md`. Изменения архитектуры после согласования вносятся отдельным решением с фиксацией в `CHANGELOG.md`; вопросы A-01, A-02, A-06, A-07 отложены до этапа 1 и закрываются до ограниченного запуска.
**Нормативная база:** `VIBE_CODING_STANDARD.docx` (MES-D066, дополнения MES-D067), пп. 2.5, 3.2, 3.8, 5.

## 1. Назначение и границы

Документ описывает, как согласованные требования FR-01–FR-12 и NFR-01–NFR-12 реализуются в одном локальном приложении на ПК: слои, модули, схему данных, интеграции, механизмы защиты данных, резервирования и отчётности. Вне границ документа: тексты интерфейса, точные экранные формы, план тестов (отдельный документ `TEST_PLAN.md`), оценки сроков, стоимость эксплуатации и порядок обновления версий после MVP.

Архитектура рассчитана на целевой ПК (MES-D089, 2 ядра / 4 потока, 16 ГБ ОЗУ) и объёмы MVP: единицы бизнесов, десятки групп, сотни обращений в год (NFR-07). Многопользовательская серверная инфраструктура, внешний хостинг и облачная БД не проектируются (MES-D069, MES-D090).

## 2. Принципы и ограничения

| № | Принцип | Источник |
|---|---|---|
| P1 | Модульный монолит: один процесс, разделение интерфейса, бизнес-логики и адаптеров; внутренние контракты между модулями через сервисный слой, без прямого доступа модулей к чужим таблицам | PROJECT_CONTEXT (интеграция с MFB), MES-D036 |
| P2 | Единый реестр модулей: идентификатор, версия, назначение, разрешённые данные и действия, события, конфигурация, состояние | MES-D036 |
| P3 | Изоляция владельцев и бизнесов: каждый запрос к данным ограничен `business_id`, принадлежность определяется профилем; смешивание запрещено | MES-D006, MES-D023, NFR-02 |
| P4 | Персональные данные — `LOCAL_ONLY`: только локальная БД и локальные файлы; в модели ИИ и внешние сервисы — только обезличенный текст | MES-D073, NFR-03 |
| P5 | Внешние действия в адрес клиентов и площадок выполняет оператор вручную; MES готовит материалы, планы и пакеты согласования | MES-D100 |
| P6 | Любое платное действие — только после отдельного согласования; бюджетные лимиты не являются разрешением на расход | MES-D030, MES-D099 |
| P7 | Отказ от тяжёлых оболочек: без Docker, без внешней СУБД, без SPA и обязательной сборки Node.js | MES-D091 |
| P8 | Воспроизводимость: каждое требование проверяется тестом или документированной проверкой; тесты не подгоняются под реализацию | NFR-12, MES-D067 |
| P9 | Доступ: до приёмки — только оператор; после переноса на ПК владельца — один профиль без отдельного входа в MES, защита учётной записью Windows | MES-D059, MES-D109 |
| P10 | Секреты (SMTP, Telegram, ключ OpenRouter, ключ архивов) — только в локальном хранилище ОС, вне Git и документов | MES-D071, MES-D102 |
| P11 | Кодинг не начинается без отдельного явного согласия пользователя, полученного по завершении проектирования; до согласия код не пишется и не изменяется | MES-D128 |

## 3. Среда, процесс и развёртывание

- **ОС:** Windows 10/11 x64 (MES-D089). Поддержка Linux не требуется; код не должен использовать Windows-специфичные вызовы вне адаптера `secrets_windows`.
- **Язык и стек:** Python 3.12, FastAPI, Uvicorn (один worker), Jinja2, SQLite (WAL), Pydantic v2, httpx, APScheduler, pytest (MES-D091).
- **Запуск:** виртуальное окружение `.venv`, скрипт `start_mes.bat`, ярлык на рабочем столе и, при желании, в автозапуске. Сервер слушает только `127.0.0.1`, порт по умолчанию `8765`, значение хранится в настройках (MES-D090).
- **Каталоги:** `app/` — код, `templates/` и `static/` — интерфейс, `data/mes.sqlite3` — БД, `data/files/` — загруженные файлы (фотографии материалов), `data/logs/` — журналы, `data/backups/` — только манифесты; архивы копий пишутся на внешний диск (MES-D108).
- **Обновление:** остановка приложения → обязательная резервная копия → замена каталога кода → установка фиксированных версий зависимостей → миграции БД → запуск и проверка. Откат — восстановление из копии.
- **Зависимости:** фиксированные версии в `requirements.txt`; лицензии проверяются до включения (NFR-11). Новые зависимости — только с обоснованием.

## 4. Слои приложения

| Слой | Каталог | Ответственность | Запрещено |
|---|---|---|---|
| Веб-интерфейс | `app/web` | Маршруты FastAPI, серверные шаблоны Jinja2, статические файлы, формы и валидация ввода, отображение ошибок | Бизнес-логика, прямые SQL-запросы, внешние вызовы |
| Сервисы | `app/services` | Транзакционные сценарии: учёт групп, обращения, повторные контакты, материалы, пакеты согласования, согласия, мониторинг, аналитика, уведомления, копии, уничтожение данных | HTML, работа с HTTP-запросами, хранение секретов |
| Домен | `app/domain` | Сущности, статусы, расчёт заполнения, правила блокировок (согласие, пакет, платное размещение), валидаторы, политики | Любой ввод-вывод, импорт слоёв `web`/`services` |
| Адаптеры | `app/adapters` | OpenRouter, Yandex SMTP, Telegram Bot API, загрузка страниц, шифрованные архивы, DPAPI, системные часы | Бизнес-правила, знание о таблицах |
| Инфраструктура | `app/infra` | Подключение к SQLite, миграции, конфигурация, планировщик, журналирование, файловое хранилище | Прямая работа с доменными объектами |
| Реестр модулей | `app/modules.py` | Описания MOD-*, версии, состояние, включение/отключение, диагностика | Хранение данных бизнеса |

Правило зависимостей: `web → services → domain`; `services → adapters` и `services → infra`; `domain` не зависит от остальных слоёв; `adapters` не импортируют `services`. Нарушение правила считается дефектом архитектуры.

## 5. Реестр модулей (MES-D036)

| ID | Назначение | Данные | Действия | События | Требования |
|---|---|---|---|---|---|
| `MOD-GROUPS` | Направления, группы, расписание, вместимость, занятость | `direction`, `group`, `occupancy_snapshot` | Ведение справочников, фиксация занятости, пометка «не сообщено» | `group.created`, `group.updated`, `occupancy.captured` | FR-01, MES-D103 |
| `MOD-LOAD` | Расчёт заполнения и приоритет недозагруженных групп | `group`, `occupancy_snapshot` | Пересчёт, формирование списка приоритетов, предупреждение о расхождении вместимости | `load.recalculated` | FR-02, NFR-07 |
| `MOD-INQUIRY` | Клиентский цикл обращения | `inquiry`, `contact_attempt` | Создание, смена статусов, следующее действие, контроль незавершённых | `inquiry.created`, `inquiry.status_changed` | FR-03, MES-D073 |
| `MOD-CONTACT` | Повторный контакт | `contact_attempt` | Подготовка текста и канала, подтверждение, фиксация результата, отмена | `contact.prepared`, `contact.approved`, `contact.executed` | FR-04, MES-D064, MES-D101 |
| `MOD-MATERIALS` | Материалы и черновики | `material` | Создание вручную и через ИИ, версии, признак «создано с применением ИИ» | `material.created`, `material.approved` | FR-05, MES-D081 |
| `MOD-APPROVAL` | Пакеты согласования | `approval_package`, `approval_item` | Выдача пакета с одним каналом и сроком, отзыв, истечение, блокировка платного | `approval.granted`, `approval.revoked`, `approval.expired` | FR-05, MES-D046, MES-D047, MES-D080 |
| `MOD-CONSENT` | Согласия и отметки | `consent`, `consent_text`, `image_consent` | Фиксация, отзыв, проверка действующего согласия по каналу | `consent.given`, `consent.revoked` | FR-08, MES-D084–MES-D088 |
| `MOD-MARKET` | Мониторинг конкурентов и рынка | `market_observation`, `market_report`, `research_usage` | Сбор по расписанию в пределах лимитов, формирование отчётов | `market.collected`, `market.report_ready` | FR-07, MES-D052, MES-D105, MES-D106 |
| `MOD-ANALYTICS` | Аналитика цикла и показатель успеха | `anonymized_aggregate`, `metric_target` | Расчёт показателей, сверка с целью, отметка неполноты данных | `analytics.calculated` | FR-06, MES-D107 |
| `MOD-AI` | ИИ-операции | `ai_operation`, `ai_budget_usage` | Обезличивание, вызов модели, учёт расхода, остановка на лимите | `ai.call.succeeded`, `ai.call.failed`, `ai.limit.reached` | FR-11, MES-D097–MES-D099 |
| `MOD-NOTIFY` | Уведомления и доставка | `notification` | Очередь, повторы, дедупликация, резервный канал | `notify.queued`, `notify.sent`, `notify.failed` | FR-10, MES-D041 |
| `MOD-BACKUP` | Резервное копирование | `backup_log` | Копия при изменениях, ротация, проверка восстановления | `backup.created`, `backup.skipped`, `backup.verified` | FR-12, MES-D108 |
| `MOD-RETENTION` | Сроки хранения и уничтожение | `deletion_log` | Удаление по срокам, обезличенные агрегаты, отчёт об удалении | `retention.deleted` | FR-09, MES-D086 |
| `MOD-JOURNAL` | Журналы и технический отчёт | `audit_log`, `tech_log` | Запись событий, санитизация, недельный отчёт | `journal.report_ready` | FR-10, NFR-05, MES-D055 |
| `MOD-SETTINGS` | Настройки | `setting`, `job_state` | Расписание задач, пороги, параметры лимитов | `settings.updated` | MES-D106, MES-D105 |
| `MOD-ACCESS` | Профиль установки и доступ | `owner`, `business` | Выбор активного бизнеса, фиксация учётной записи ОС в журнале | `access.business_selected` | NFR-04, MES-D109 |

Каждый модуль имеет версию (`0.1.0` для MVP), состояние (`enabled`, `degraded`, `disabled`) и краткую диагностику; состояние и версии попадают в еженедельный технический отчёт (FR-10). Отключение модуля не должно нарушать целостность данных других модулей.

## 6. Ключевые сценарии

1. **Учёт групп и загрузка (FR-01, FR-02).** Оператор вводит направление и группу, отмечает известную занятость; при неизвестных данных поля остаются пустыми, а группа получает признак `data_state = unknown`. Заполнение считается на чтении (хранимых «долей заполнения» нет), список приоритетов сортируется по числу свободных мест, затем по группам без данных. Расхождение «занято + свободно ≠ вместимость» показывается предупреждением и не исправляется автоматически.
2. **Обращение → запись → аналитика (FR-03, FR-06, MES-D107).** Обращение создаётся с обязательной привязкой к группе; статусы меняются только по разрешённым переходам; дата фиксируется при переходе в «клиент» или «отказ». Фактическая занятость вводится отдельно и служит источником показателя успеха; само обращение цель не подтверждает.
3. **Материалы → пакет → внешнее действие (FR-05).** Черновик создаётся без подтверждения; передача материала во внешний канал требует действующего пакета согласования по этому каналу и, для рекламного сообщения, действующей отметки согласия. Пакет ограничен одним каналом, набором материалов, аудиторией, периодом и датами; внешнее действие фиксирует оператор вручную (MES-D100) и отмечает в MES факт ручной публикации с каналом и датой (MES-D134).
4. **Мониторинг рынка (FR-07).** Планировщик запускает сбор; сервис проверяет остаток лимитов (источники, запросы, минуты) до каждого шага, при 80 % выдаёт предупреждение, при достижении лимита останавливается и сохраняет промежуточный результат. Отчёт содержит источник, дату, характер изменения, значимость и вывод.
5. **Показатель успеха (FR-06, MES-D107).** База фиксируется снимком от 2026-11-18 (33 из 67 мест) в `metric_target`; текущее значение считается по известным данным, группы «не сообщено» исключаются; для китайского направления цель 70 % оценивается только при подтверждённой вместимости, иначе выводится «нет данных». Сверка выполняется ежемесячно и по запросу.
6. **Резервное копирование (FR-12).** Планировщик проверяет наличие изменений; при отсутствии пишет `skipped_no_changes` и копию не создаёт; при отсутствии внешнего диска — `skipped_no_disk` и напоминание; при наличии изменений создаёт шифрованный архив, запись в `backup_log` и выполняет ротацию.
7. **Уничтожение данных (FR-09).** Перед удалением формируются обезличенные агрегаты; удаление выполняется по категориям, факт фиксируется в `deletion_log` без персональных данных; отсутствие записей проверяется в той же транзакции.

## 7. Планировщик и фоновые задачи

| Задача | Расписание (MSK) | Догоняющий запуск | Обработка отказа |
|---|---|---|---|
| `job.backup.daily` | 02:00 ежедневно | да, при следующем старте | пропуск с записью, напоминание, работа не останавливается |
| `job.retention.daily` | 03:00 ежедневно | да | повтор при следующем запуске, ошибка в техжурнал |
| `job.market.weekly` | понедельник 10:00 | да, один раз | промежуточный результат, ошибка источника фиксируется |
| `job.report.weekly` | понедельник 11:00 | да, один раз | отчёт формируется из доступных данных |
| `job.market.monthly` | 1-е число 11:00 | да, один раз | как у недельного отчёта |
| `job.backup.verify_reminder` | 1-е число 12:00 | нет | напоминание оператору, проверка выполняется вручную |
| `job.budget.daily` | 00:05 ежедневно | да | сверка расхода по журналу ИИ-операций |

Реализация — APScheduler в процессе приложения; отдельный сервис и права администратора не требуются. Факт выполнения хранится в `job_state` (последний успешный запуск, плановое время, признак `catch_up`), полная история запусков — в `job_run` (MES-D241). Повторный запуск задачи за тот же период не создаёт дублей: каждая задача идемпотентна по ключу периода (дата, неделя, месяц). Задачи выполняются только при запущенном приложении; при выключенном ПК MES догоняет их при следующем старте (MES-D106). Догоняющий запуск выполняется один на тип задачи за весь пропущенный период (MES-D130): отдельные запуски за каждый пропущенный период не выполняются, в `job_state` и отчёте фиксируются признак `catch_up` и охваченный период, лимиты MES-D105 расходуются в неделе фактического запуска. Сбой задачи не останавливает планировщик: он записывается в `job_run` и становится срочным событием `job.failed`. Очередь уведомлений обслуживается одноразовыми пробуждениями `job.notify.queue` на время `next_attempt_at` и после каждой плановой задачи; постоянного частого опроса нет.

## 8. Интеграции и внешние границы

| Направление | Адаптер | Протокол | Передаваемые данные | Ограничения |
|---|---|---|---|---|
| Генерация текстов | `adapters/ai_openrouter` | HTTPS, OpenRouter API | Только обезличенный текст задания и параметры | Модели из согласованного перечня, лимит 3 $/мес, лимит 3 $/мес на ключе провайдера с месячным сбросом по UTC (MES-D132), обезличивание до вызова (MES-D098, MES-D099) |
| Отчёты и уведомления | `adapters/email_smtp` | Yandex SMTP, SSL 465 | Обезличенные агрегаты, технические отчёты | Выключено до настройки канала (MES-D102), секреты в DPAPI |
| Срочные уведомления | `adapters/telegram` | Telegram Bot API | Текст без персональных данных | Только после настройки токена, резервный канал (MES-D029, MES-D041) |
| Мониторинг рынка | `adapters/web_fetch` | HTTPS GET | Публичные страницы источников | Открытые источники, лимиты MES-D105, robots.txt и условия площадок; обход CAPTCHA — только по MES-D060 после явного подтверждения пользователя (MES-D123) |
| Резервные копии | `adapters/archive` | Локальная ФС | БД, файлы, манифест | AES-256, внешний диск, ключ в DPAPI (MES-D108) |

Публичного API и входящих сетевых подключений нет: сервер слушает только `127.0.0.1`. Исходящие соединения допускаются только через перечисленные адаптеры и только к доменам из разрешённого списка; произвольные сетевые запросы из кода приложения запрещены. Каждый внешний вызов пишется в техжурнал без персональных данных.

**Открытый архитектурный вопрос A-01:** источник выполнения поисковых запросов для мониторинга (бесплатный и разрешённый условиями способ). До решения на этапе 1 мониторинг работает по списку URL, заданному оператором, и страницам сайтов; поисковые запросы не выполняются, счётчик запросов остаётся нулевым. Платные поисковые API не подключаются (MES-D030, MES-D105).

## 9. Обезличивание данных для ИИ (FR-11)

- В модель передаётся текст задания без персональных данных из чёрного списка (MES-D133): перечень разрешённых полей отдельно не ограничивается, запрет сочетаний данных не вводится — риск узнаваемости ребёнка по сочетанию принят пользователем.
- Имена, телефоны, адреса, адреса электронной почты, сведения о школе и классе с фамилией преподавателя, свободные заметки оператора, названия конкретных детей и адреса заменяются токенами (`[РОДИТЕЛЬ]`, `[РЕБЁНОК]`, `[ТЕЛЕФОН]`, `[АДРЕС]`) до отправки; после подстановки выполняется повторная проверка шаблонами; при обнаружении персональных данных вызов отменяется и фиксируется нарушение.
- Условия OpenRouter проверяются до подключения (`docs/LEGAL_CHECK.md`, п. 5.4; MES-D132, MES-D133).
- Запрещено передавать карточку обращения целиком, реестр согласий, фотографии и любые файлы из `data/files/`.
- Шаблоны заданий хранятся в `app/templates/prompts` с версией; версия шаблона и модели записывается в `ai_operation` вместе с расходом.

## 10. Схема данных (SQLite)

Правила: все таблицы ссылаются на `business_id` (прямо или через родителя); удаление бизнеса каскадное, удаление владельца запрещено при наличии бизнесов; строки-справочники не удаляются физически при наличии связей. Даты и время — ISO-8601 в UTC, отображение — в MSK (NFR-09). Неизвестное значение хранится как `NULL` + `data_state = 'unknown'`, а не как ноль. Персональные данные не дублируются в служебных таблицах и журналах.

```sql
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
  age_group TEXT,               -- MES-D159: значение по умолчанию для групп
  lesson_format TEXT,           -- MES-D159: значение по умолчанию для групп
  price_rub INTEGER CHECK (price_rub IS NULL OR price_rub >= 0),
  note TEXT,
  UNIQUE (business_id, name, age_group)
);

CREATE TABLE study_group (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  direction_id INTEGER NOT NULL REFERENCES direction(id) ON DELETE RESTRICT,
  weekdays TEXT NOT NULL,                -- '1,3'; совместимое представление дней
  start_time TEXT NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
                                         -- время первого дня; совместимое представление
  capacity INTEGER CHECK (capacity IS NULL OR capacity > 0),
  enrolled INTEGER CHECK (enrolled IS NULL OR enrolled >= 0),
  free_seats INTEGER CHECK (free_seats IS NULL OR free_seats >= 0),
  age_group TEXT,                        -- MES-D158: собственное значение группы
  lesson_format TEXT,                    -- MES-D158: собственное значение группы
  price_rub INTEGER CHECK (price_rub IS NULL OR price_rub >= 0),
                                         -- MES-D158: собственное значение группы
  data_state TEXT NOT NULL DEFAULT 'unknown'
    CHECK (data_state IN ('actual','unknown')),
  status TEXT NOT NULL DEFAULT 'active'
    CHECK (status IN ('active','recruiting','closed')),
  note TEXT,
  updated_at TEXT NOT NULL
);

-- С версии схемы 4 (MES-D157): расписание по дням; у каждого дня своё время.
CREATE TABLE study_group_schedule (
  group_id INTEGER NOT NULL REFERENCES study_group(id) ON DELETE CASCADE,
  weekday INTEGER NOT NULL CHECK (weekday BETWEEN 1 AND 7),
  start_time TEXT NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
  PRIMARY KEY (group_id, weekday)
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
```

```sql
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
  child_ref TEXT,                        -- обезличенный номер, не имя (MES-D197)
  confirmed INTEGER NOT NULL CHECK (confirmed IN (0,1)),
  basis TEXT,
  confirmed_at TEXT,
  confirmed_by TEXT,                     -- версия 8 (MES-D197): учётная запись ОС
  note TEXT
);

-- Версия 8 (MES-D197): отметки о наличии внешних документов. Реестр согласий
-- в MES не ведётся (MES-D126, MES-D162, MES-D168); содержимое, версии текстов,
-- пути к файлам и персональные данные не хранятся.
CREATE TABLE consent_mark (
  id INTEGER PRIMARY KEY,
  business_id INTEGER NOT NULL REFERENCES business(id) ON DELETE CASCADE,
  purpose TEXT NOT NULL
    CHECK (purpose IN ('parent_data','child_data','photo','ads','processing_order')),
  has_document INTEGER NOT NULL DEFAULT 0 CHECK (has_document IN (0,1)),
  marked_at TEXT,
  marked_by TEXT,
  revoked_marked_at TEXT,
  operator_confirmed_at TEXT,            -- MES-D173–MES-D175: до следующего отзыва
  note TEXT,
  updated_at TEXT NOT NULL,
  UNIQUE (business_id, purpose)
);

CREATE INDEX idx_consent_mark_business ON consent_mark(business_id, purpose);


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
```

```sql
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
```

```sql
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
```

Для этапа 3 новая миграция добавляет таблицу событий обращения: дата, тип и необходимые ссылки, в том числе прежняя группа при смене. События фиксируют смену группы, отказ, повторное открытие, переход в клиент и напоминания. Карточка и история удаляются вместе после формирования обезличенных итогов; имена, контакты и платёжные данные не дублируются (MES-D152).

### 10.1 Правила расчёта заполнения

- `fill_pct` вычисляется только для групп с `data_state = 'actual'`, заполненной вместимостью и занятостью; иначе `NULL` и признак «не сообщено».
- Приоритет недозагруженных групп: сначала группы с известным `free_seats > 0` по убыванию, затем группы со статусом `recruiting` и `data_state = 'unknown'` как «требуют уточнения».
- Если `enrolled + free_seats ≠ capacity`, выводится предупреждение; значения не пересчитываются и не подменяются.
- Средняя заполненность для показателя успеха считается только по группам с `fill_pct IS NOT NULL`; знаменатель и число учтённых групп отображаются рядом со значением.

### 10.2 Показатель успеха в данных (MES-D107)

| Код | База | Цель | Срок | Источник |
|---|---|---|---|---|
| `seats_gain_other` | 33 занятых места (67 известных мест), снимок 2026-11-18, направления кроме китайского | 45 занятых мест (+12) | 2 полных календарных месяца после ограниченного запуска | `occupancy_snapshot`, `study_group` |
| `chinese_fill_pct` | не определена (данных нет) | 70 % подтверждённой вместимости | 2 полных календарных месяца после ограниченного запуска | `study_group` китайского направления |

`launch_date` заполняется при ограниченном запуске и не меняется без решения; при отсутствии подтверждённой вместимости китайских групп `status = 'no_data'`, и цель не признаётся выполненной.

### 10.3 Проверки, которые невозможно выразить в DDL

Эти правила реализуются в сервисном слое и покрываются тестами:

1. Рекламное сообщение или размещение по каналу невозможно без действующей отметки согласия по этому каналу (`consent.purpose = 'ads_channel'`, `revoked_at IS NULL`).
2. Передача материала во внешний канал невозможна без активного пакета (`approval_package.status = 'active'`, текущая дата в пределах `period_start..period_end`, материал входит в `approval_item`). Факт публикации подтверждается записью о ручном размещении (канал, дата); поля записи добавляются миграцией этапа 4 (MES-D134).
3. Платное размещение невозможно, если в пакете `paid_placement = 0` и нет отдельного согласования.
4. Загрузка и использование фотографии невозможны без `image_consent.confirmed = 1`.
5. Обработка реальных персональных данных не начинается без `business.rkn_notice_confirmed_at`.
6. Персональные данные не попадают в `tech_log`, `audit_log`, `deletion_log` и в тексты уведомлений: перед записью выполняется санитизация.
7. Обращение не может быть создано без `group_id`; смена статуса выполняется только по разрешённому переходу.

### 10.4 Миграции и целостность

- Миграции — SQL-файлы `app/infra/migrations/NNNN_*.sql`, применяются по порядку, текущая версия — `PRAGMA user_version`.
- Перед миграцией создаётся резервная копия; при ошибке миграции приложение не запускается и сообщает причину.
- При старте выполняется `PRAGMA foreign_keys = ON`, `journal_mode = WAL`, `busy_timeout = 5000`.
- Раз в неделю (в техническом отчёте) выполняется `PRAGMA integrity_check` и выводятся размеры БД, файлов и журналов в МБ (FR-10).
- Удаление строк по срокам выполняется только модулем `MOD-RETENTION`; каскадное удаление бизнеса — только через сервис с записью в `deletion_log`.

### 10.6 Схема этапа 7 (миграция `0011_notifications_and_reports.sql`)

- `notification` пересоздана с переносом всех строк: перечень состояний расширен до `queued`, `sending`, `sent`, `failed`, `fallback`, `uncertain`; добавлены `updated_at`, `next_attempt_at`, `error_code`, `last_error`. `event_id` остаётся UNIQUE, внешний ключ на `business` и индексы сохранены.
- `job_run` — история запусков планировщика: `job_id`, период, плановое/фактическое время, длительность, статус, `catch_up`, безопасный код ошибки. Общий helper `execute_job` пишет историю для всех задач; `job_state` продолжает хранить только последнее состояние. Срок хранения строк истории — 15 календарных дней (MES-D242): очистка идемпотентна, транзакционна, выполняется в существующем процессе MES после догоняющих задач при старте и в ежедневной задаче; `notification`, `tech_log`, `audit_log`, резервные копии и бизнес-данные этим правилом не затрагиваются.
- `setting_change` — факт изменения настроек и интеграций: время, область, имя параметра и вид изменения; старые и новые значения (в том числе секреты и адреса) не сохраняются.
- `tech_report` — сформированные отчёты: период, время формирования, признак догоняющего запуска, текст, снимок размера проекта по категориям, состояние email-доставки и срок хранения (15 дней). Уникальность `(period_start, period_end)` не допускает дубль за период.

### 10.7 Классификация полей с персональными данными

| Поле | Класс | Основание | Срок |
|---|---|---|---|
| `owner.contact` | конфиденциально | служебный контакт владельца | до удаления профиля |
| `inquiry.parent_name`, `parent_contact`, `child_name`, `child_age` | `LOCAL_ONLY` | согласие (MES-D084) | `retention_days` от `last_contact_at` (для «БАБА-КЛАВА» 30 дней) |
| `contact_attempt.prepared_text`, `result` | `LOCAL_ONLY` | согласие | вместе с обращением |
| `consent.parent_name`, `parent_contact`, `child_name` | `LOCAL_ONLY` | доказательство согласия (MES-D085) | 30 дней (риск утраты доказательств принят, MES-D086) |
| `image_consent.child_ref`, `photo.file_path` | `LOCAL_ONLY` | согласие на изображение (MES-D088) | 30 дней |
| `ai_operation.*`, `tech_log.*`, `audit_log.*`, `deletion_log.*` | без ПД | — | по журналу (без персональных данных) |

## 11. Безопасность и защита данных

- **Сетевой контур:** сервер слушает только `127.0.0.1`; порт не публикуется; брандмауэр не требует правил. Входящие подключения из локальной сети невозможны (MES-D090).
- **Доступ:** до приёмки — оператор; после переноса — один профиль владельца без отдельного входа в MES (MES-D109). Защита обеспечивается учётной записью Windows: пароль, автоблокировка экрана, минимальные права. `audit_log.os_user` фиксирует учётную запись ОС; пароли в MES не хранятся.
- **Секреты:** файл `data/secrets.bin` шифруется DPAPI текущей учётной записью; в Git, документы, журналы и отчёты секреты не попадают (MES-D102). Ротация — при смене пароля SMTP или токена бота; старые значения удаляются. Исключение — ключ резервных копий: парольную фразу задаёт оператор, ключ восстановления хранится отдельно от ПК и от USB-диска с копиями и не хранится в `secrets.bin` (MES-D118). Ключ OpenRouter хранится только в `data/secrets.bin`; `.env` используется как разовый источник импорта при старте и после импорта удаляется (MES-D200).
- **Шифрование данных:** резервные копии — архивы AES-256 (MES-D108). Шифрование диска обязательным условием MVP не является: риск работы без шифрования принят пользователем (MES-D124), компенсации — ограничение физического доступа, пароль и автоблокировка учётной записи Windows (MES-D109), копии вне ПК. Шифрование самой БД в MVP не выполняется (A-02 закрыт решением MES-D124).
- **Ввод и вывод:** валидация всех форм через Pydantic-схемы; параметризованные SQL-запросы (без конкатенации); Jinja2 с автоэкранированием; загрузка файлов — только `image/jpeg` и `image/png`, ограничение размера до 5 МБ на файл и 6 МБ на тело запроса (MES-D196), проверка содержимого по сигнатуре, хранение в `data/files/photos/` вне каталога статических файлов, имя файла от браузера не используется как путь. Многочастные формы проходят ту же проверку CSRF: токен передаётся полем формы и проверяется до разбора файла (MES-D196).
- **Защита локального интерфейса (MES-D117):** токен CSRF на каждый POST с проверкой на сервере; проверка заголовков `Host` и `Origin` (только `127.0.0.1` и фактический порт); запрет встраивания во фреймы (`X-Frame-Options: DENY`, CSP `frame-ancestors 'none'`); заголовки безопасности: CSP без inline-скриптов, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`; страницы с данными не кешируются. Модель доступа по MES-D109 не меняется.
- **Защита от случайного удаления:** справочники с зависимостями не удаляются; удаление бизнеса и владельца требует подтверждения и записи в `audit_log`; критичные файлы проекта не участвуют в автоочистке.
- **Инциденты:** факт инцидента фиксируется в техжурнале, владелец уведомляется в порядке `docs/PERSONAL_DATA_PROTECTION.md` (24/72 часа); персональные данные в уведомление не включаются.

## 12. Надёжность и обработка ошибок

- Единый формат ошибки: `code`, `message`, `details` (без персональных данных). Коды: `VALIDATION_ERROR`, `STATE_CONFLICT`, `CONSENT_REQUIRED`, `APPROVAL_REQUIRED`, `RKN_NOT_CONFIRMED`, `AI_LIMIT_REACHED`, `AI_PII_BLOCKED`, `CHANNEL_NOT_CONFIGURED`, `EXTERNAL_UNAVAILABLE`, `STORAGE_LIMIT`, `BACKUP_SKIPPED`, `INTERNAL_ERROR`.
- Все изменения данных — в транзакции; частично применённых операций нет.
- Внешние вызовы: таймаут 60 с для ИИ, 30 с для страниц и почты; не более двух повторов с задержкой; результат каждой попытки фиксируется. Повтор не создаёт дублей (ключи идемпотентности).
- Деградация: недоступность сети, ИИ, почты или Telegram не останавливает учёт групп, обращения и подготовку материалов; функции помечаются как недоступные, операция попадает в очередь или откладывается.
- Уведомления: `event_id` уникален, повторная постановка того же события не создаёт второе сообщение; срочные события отображаются в «Требует внимания» независимо от доставки Telegram (MES-D139).
- **Очередь FR-10 (MES-D241):** после первой временной ошибки назначается ровно один повтор через 10 минут, после второй автоматических повторов нет; постоянная ошибка не повторяется; неопределённый результат внешней отправки переводится в `uncertain` без повтора. Время следующей попытки хранится в `notification.next_attempt_at`, поэтому повтор переживает перезапуск. При старте незавершённый `sending` переводится в `uncertain`, `queued` продолжает обрабатываться. Выключенный или ненастроенный канал не отправляет ничего: срочное событие остаётся в «Требует внимания» со статусом `fallback`. Обработка очереди выполняется одноразовыми пробуждениями планировщика (`job.notify.queue`) на фактическое время повтора и после каждой плановой задачи, без постоянного частого опроса. **Ручная отправка готового отчёта (MES-D242):** отдельная кнопка на экране отчёта с обязательным подтверждением (период и адресат `ddnsev@yandex.ru`); запрос создаёт запись очереди, письмо отправляет тот же адаптер SMTP, прямого вызова из веб-обработчика нет; действуют те же правила повторов; ключ дедупликации — отчёт и одноразовый идентификатор подтверждения, поэтому двойной клик дубля не создаёт, а каждая осознанная повторная отправка требует новой формы; при выключенном или ненастроенном канале письмо не ставится в очередь и показывается причина; старые отчёты автоматически не досылаются.
- **Проверка восстановления (ежемесячно, вручную):** распаковать архив на чистой установке → запустить MES → выполнить `PRAGMA integrity_check` → сверить число бизнесов, групп, обращений и согласий с записью `backup_log` → зафиксировать результат и замечания. Проверка без фактического запуска не считается выполненной (FR-12, MES-D067).

## 13. Наблюдаемость и отчётность

- `tech_log` — технические события (модуль, код, уровень, длительность, результат) без персональных данных; `audit_log` — действия пользователя (выбор бизнеса, создание и изменение сущностей, отзыв согласия, выдача пакета, запуск проверки восстановления).
- Ротация журналов: файлы в `data/logs/` по 5 МБ, хранение 30 дней; ротированный файл получает имя с датой и временем (`mes-YYYYMMDD-HHMMSS.log`), активный `mes.log` не теряется, другие файлы не затрагиваются (MES-D241). В БД — только последние записи, старые выгружаются в файл.
- **Еженедельный технический отчёт (MES-D055, FR-10):** выполненные и неуспешные задания, ошибки с причинами и последствиями, повторы и результаты, состояние и версии модулей, изменения конфигурации и интеграций, сводка журнала, размеры всех файлов и БД в МБ, результат `integrity_check`, состояние копий и расходы ИИ по лимитам. Отчёт формируется понедельник 11:00 MSK за предыдущую полную неделю, при пропуске — один сводный догоняющий отчёт (MES-D130); расписание меняется в настройках. Сформированные отчёты и их размерные снимки хранятся 15 календарных дней, срок хранения исходных журналов (30 дней) не сокращается. Размер каталога проекта измеряется один раз при формировании отчёта по метаданным, без перехода по symlink/junction за пределы проекта; категории (БД, журналы, runtime, код, прочее) показываются отдельно и не складываются дважды. При первом замере выводится «нет предыдущего замера», при недоступности объекта — частичный результат с причиной. История запусков хранится в `job_run`, изменения настроек — в `setting_change` (только имена и время). Строки `job_run` хранятся 15 календарных дней (MES-D242): очистка выполняется после догоняющих задач при старте и в ежедневной задаче, сроки отчётов (15 дней), журналов (30 дней) и бизнес-данных не меняются. Если догоняющий период длиннее срока хранения истории, отсутствующая детализация прямо обозначается в отчёте как недоступная и не восстанавливается. Ручная отправка готового отчёта выполняется отдельной кнопкой с подтверждением через очередь уведомлений (MES-D242).
- Показатели производительности (NFR-07): время ответа интерфейсных операций до 1 с, расчёт загрузки и аналитики — до нескольких секунд; превышение фиксируется в техжурнале с объёмом данных на момент замера.

## 14. Тестирование

- Уровни: модульные (домен и сервисы), интеграционные (БД, миграции, адаптеры с подменой), сквозные (маршрут → сервис → БД → отчёт), приёмочные (критерии 1–22).
- Внешние системы в тестах подменяются: ИИ — детерминированным фейком с фиксированным ответом и расходом, SMTP и Telegram — записывающими заглушками, загрузка страниц — локальными файлами. Часы и планировщик инъектируются, чтобы проверять догоняющие запуски без ожидания.
- Тестовые данные обезличены; реальные персональные данные в тестах не используются. Набор данных повторяет структуру клуба: 12 групп с известной занятостью, 3 группы «не сообщено», направления включая китайский язык без подтверждённой вместимости.
- Для критичных правил обязательны негативные тесты: отсутствие согласия, истёкший или отозванный пакет, платное размещение без согласования, попытка передачи ПД в ИИ, превышение лимитов исследования и бюджета, отсутствие внешнего диска, пропуск проверки восстановления.
- Правила: тесты не ослабляются и не переписываются под реализацию; после трёх неудачных попыток задача передаётся человеку (MES-D067). Подробности, идентификаторы тестов и матрица покрытия — `TEST_PLAN.md`; результаты фактических проверок — `TEST_REPORT.md` на этапе 7.
- Приёмка: журнал этапов (MES-D110), чек-лист критериев 1–22, независимая проверка отдельной сессией.

## 15. Риски и открытые вопросы

| ID | Вопрос / риск | Влияние | Когда закрыть |
|---|---|---|---|
| A-01 | Поиск источников | Открытые каталоги и карты с разрешённым автоматическим доступом (MES-D140) | Согласовано |
| A-02 | Статус BitLocker на ПК оператора и владельцев; шифрование БД при его отсутствии | **Закрыт 2026-11-22 (MES-D124):** для MVP риск работы без шифрования диска принят, шифрование БД не вводится; для каждого другого бизнеса режим устанавливается отдельно | Закрыт 2026-11-22 |
| A-03 | Способ электронного подтверждения согласия (MES-D085) | Меняется только значение `confirmation_method`, схема не меняется | Этап 4, до работы с реальными данными |
| A-04 | Форматы ИИ-материалов и маркировка (MES-D081, 243-ФЗ с 01.03.2027) | В MVP изображения не генерируются; поле `ai_generated` уже есть | После MVP, отдельным решением |
| A-05 | Адреса и темы писем, имя Telegram-бота | Тестовая доставка Telegram с целевого ПК обязательна к запуску (MES-D139) | До ограниченного запуска |
| A-06 | Библиотека для AES-256 архивов | **Закрыт на этапе 1:** используется `cryptography` (AES-256-GCM, PBKDF2-HMAC-SHA256, 200 000 итераций), контейнер `MESBK1`; библиотека входит в стек, лицензия проверена. Схема данных не менялась | Закрыт 2026-11-22 |
| A-07 | Порт по умолчанию `8765` и его занятость на целевом ПК | **Закрыт на этапе 1:** сервер слушает только `127.0.0.1:8765`, порт на целевом ПК свободен (проверено `netstat`/HTTP-запросом) | Закрыт 2026-11-22 |
| A-08 | Порядок обновления и переноса данных на ПК владельца | Инструкция, чистая установка и согласование сопровождения (MES-D141) | До передачи проекта владельцу |
| R-01 | Одна резервная копия на одном носителе (MES-D108) | Потеря диска означает потерю копий; риск принят пользователем | Пересмотр после проверки MVP |
| R-02 | MES не различает пользователей на одном ПК (MES-D109) | Защита зависит от блокировки Windows | Пересмотр при появлении второго пользователя |
| R-03 | Зависимость от доступности OpenRouter и качества модели | Генерация может быть недоступна; деградация без остановки учёта | Постоянно, с журналированием |
| R-04 | Windows 10 на ПК оператора без основной поддержки и без ESU (MES-D125) | Отсутствуют обновления безопасности ОС; риск утечки и компрометации ПК; риск принят пользователем, компенсации — локальный контур, ограничение физического доступа, копии вне ПК | Пересмотр при появлении ПК с поддержкой Windows 11 |

## 16. Трассировка требований

| Требование | Модули | Таблицы | Проверки |
|---|---|---|---|
| FR-01 | `MOD-GROUPS` | `direction`, `study_group`, `occupancy_snapshot` | T-FR01-* |
| FR-02 | `MOD-LOAD` | `v_group_fill`, `study_group` | T-FR02-* |
| FR-03 | `MOD-INQUIRY` | `inquiry`, `contact_attempt` | T-FR03-* |
| FR-04 | `MOD-CONTACT` | `contact_attempt`, `inquiry` | T-FR04-* |
| FR-05 | `MOD-MATERIALS`, `MOD-APPROVAL` | `material`, `approval_package`, `approval_item` | T-FR05-* |
| FR-06 | `MOD-ANALYTICS` | `anonymized_aggregate`, `metric_target`, `inquiry` | T-FR06-* |
| FR-07 | `MOD-MARKET` | `market_observation`, `market_report`, `research_usage` | T-FR07-* |
| FR-08 | `MOD-CONSENT` | `consent_text`, `consent`, `image_consent`, `photo` | T-FR08-* |
| FR-09 | `MOD-RETENTION` | `deletion_log`, `anonymized_aggregate` | T-FR09-* |
| FR-10 | `MOD-NOTIFY`, `MOD-JOURNAL` | `notification`, `tech_log`, `audit_log` | T-FR10-* |
| FR-11 | `MOD-AI` | `ai_operation`, `ai_budget_usage` | T-FR11-* |
| FR-12 | `MOD-BACKUP` | `backup_log` | T-FR12-* |
| NFR-01, NFR-04 | `MOD-ACCESS` | `owner`, `business`, `audit_log` | T-NFR01-*, T-NFR04-* |
| NFR-02, NFR-05 | `MOD-ACCESS`, `MOD-JOURNAL` | все таблицы с `business_id`, журналы | T-NFR02-*, T-NFR05-* |
| NFR-03 | `MOD-AI`, `MOD-CONSENT` | `ai_operation`, `consent` | T-NFR03-* |
| NFR-06, NFR-07 | `MOD-NOTIFY`, `MOD-LOAD` | `notification`, `v_group_fill` | T-NFR06-*, T-NFR07-* |
| NFR-08, NFR-09 | инфраструктура | `setting` | T-NFR08-*, T-NFR09-* |
| NFR-10, NFR-11 | `MOD-JOURNAL`, инфраструктура | `tech_log`, `stage_log` | T-NFR10-*, T-NFR11-* |
| NFR-12 | все модули | `stage_log`, `backup_log` | T-NFR12-* |

## 17. Состояние этапа 0

Этап 0 закрыт 2026-11-22 (MES-D113): архитектура, схема данных, план тестов и чек-лист приёмки согласованы. A-01, A-02, A-06, A-07 отложены до этапа 1 и закрываются до ограниченного запуска; A-03–A-05, A-08 — на этапах 4, после MVP и при передаче проекта. Дальнейшая работа — этап 1 «Каркас» (MES-D110): реализация приложения, миграции, изоляция данных, журналирование, резервное копирование и контроль объёма.
