# AI_ORCHESTRATOR — универсальный оркестратор двухмодельной схемы

**Статус:** реализовано в ветке `stage-ai-routing` (пакет `_tools/agent`, тесты `tests/test_agent_*.py`). Первый проект — MES; подключение других проектов — адаптером (`docs/AI_ADAPTER_MES.md`). Merge, tag и push не выполнялись.

## 1. Что это

Отдельный Python-пакет, который забирает задание, сам определяет маршрут, выдаёт наряд, выполняет его в изолированном `git worktree`, проверяет результат **без модели** и оставляет итог на подтверждение пользователю. Пакет не зависит от бизнес-логики MES: всё знание о проекте — в адаптере.

Новых зависимостей нет: используются `httpx` и `pytest` из `requirements.txt`, разбор front matter и проверка JSON-схем выполнены минимальным кодом (NFR-11).

## 2. Состав

| Файл | Назначение |
|---|---|
| `__init__.py` | версия пакета, API адаптера, публичные константы |
| `config.py` | конфигурация, `.env`, часы, учёт недельного бюджета |
| `contracts.py` | контракт задания, разбор front matter/JSON, проверка полей, ПД и секретов, минимальная проверка JSON-схем |
| `router.py` | детерминированный роутер, `decision.json` |
| `planner.py` | планировщик: наряд из восьми разделов, версии, проверка рамок |
| `executor.py` | исполнитель: изменения в allowlist, разрешённые команды, возврат |
| `verifier.py` | верификатор: контракты, файлы, diff, команды, миграции, секреты, запрет merge/tag/push |
| `workspace.py` | изолированный worktree, whitelist операций Git |
| `llm.py` | OpenRouter и mock-транспорт (работа без сети) |
| `orchestrator.py` | состояния, круги, возвраты, Assisted-режим, журнал, метрики, отчёт |
| `retention.py` | очистка накопленных данных старше 15 дней |
| `cli.py`, `__main__.py` | команды `python -m _tools.agent ...` (покрыты `tests/test_agent_cli.py`) |
| `adapters/mes.py` | адаптер проекта MES |
| `schemas/*.json` | схемы задания, наряда, итога и журнала |

## 3. Контракт задания

Формат задания после решения MES-D233: **front matter — машинный контракт оркестратора**, а существующий формат `MES_*_TASK.md` (исходное состояние → решения → объём → требования → тесты → не входит → формат отчёта) остаётся основным для ручных заданий человеку и модели в чате. Правила не дублируются: требования и критерии живут в задании, а front matter описывает только машинные рамки запуска (что можно менять, чем проверять, сколько тратить). Автоматический конвертер между форматами не вводится.

Файл задания — YAML-подобный front matter или JSON. Обязательные поля: `task_id`, `task_type`, `priority`, `objective`, `files_allowlist`, `commands_allowlist`, `acceptance`, `budget_usd`, `max_rounds`. Необязательные признаки: `touches_db`, `security`, `new_surface`, `ambiguous`, `external_actions`, `cross_module`, `previous_failures`. Необязательное поле `read_files` (MES-D236) — файлы только для чтения.

```markdown
---
task_id: mes-agent-0001
task_type: coding
priority: normal
objective: Дополнить проверку пустого списка в сервисе групп
files_allowlist:
  - app/services/groups.py
  - tests/test_groups.py
read_files:
  - app/domain/entities.py
commands_allowlist:
  - python -m pytest -q tests/test_groups.py
acceptance:
  - pytest по tests/test_groups.py проходит
budget_usd: 1.50
max_rounds: 3
---

Дополнительное описание в свободной форме.
```

Проверки до запуска моделей: обязательные поля, закрытый перечень полей (неизвестное поле — ошибка), `task_type`, уникальность `task_id`, непустой allowlist для меняющих файлы заданий, запрещённые пути (решения, стандарт, требования, данные, `.venv`), разрешённые команды, границы бюджета и кругов, отсутствие ПД и секретов. Некорректное задание не запускается и даёт понятный код ошибки (`unknown_field`, `bad_task_type`, `empty_allowlist`, `denied_path`, `personal_data_detected`, `secret_detected` и т. д.).

Read-only контекст (`read_files`, MES-D236) — необязательный список относительных путей внутри проекта. Такие файлы передаются планировщику и исполнителю только для чтения и не считаются файлами изменения: пересечение с `files_allowlist` даёт ошибку `read_file_in_allowlist`. Для чтения запрещены `.env`, `secrets.bin`, `data/`, `data_test*`, `backups*`, `secrets*`, базы (`*.db`, `*.sqlite*`, `*.db3`), дампы, резервные копии и ключи (`*.pem`, `*.key`, `*.pfx`, `*.p12`) — код `denied_secret_path`. В `task.json`, `order_vN.json` и журнале (`readonly.context`) сохраняются только пути; содержимое не записывается.

Внешние действия (публикация, рассылка, реклама, Telegram, SMTP) — отдельный признак: задание выполняется только с `--confirm-external`.

## 4. Жизненный цикл прогона

```
inbox → processing → completed | failed
```

Состояния хранятся в `index.json`; повторный запуск задания в состояниях `processing` и `completed` блокируется (`duplicate_task`). Задание со статусом `failed` может быть перезапущено после исправления.

Шаги прогона:

1. проверка задания и запись `task.json`;
2. маршрут и `decision.json`;
3. блокировки: повтор, внешние действия без подтверждения, исчерпанный бюджет;
4. снимок основной копии (`baseline`), создание worktree вне проекта на ветке `auto/<task_id>`;
5. наряд (`order_v1.json`) или прямой наряд для простого маршрута;
6. круги исполнителя: правки → команды → проверка; замечания проверки передаются в следующий круг; возврат уходит в планировщик, кроме возврата с кодом `missing_context` — тогда сильная модель не вызывается, задача останавливается и пользователь получает список недостающих read-only файлов (MES-D237);
7. при успехе — коммит в изолированной ветке, `diff.patch` (только при наличии изменений), `report.md`, `metrics.json`;
8. ожидание подтверждения пользователя (`awaiting_confirmation`); merge, tag и push не выполняются.

## 5. Каталог прогона

```
<runs>/<task_id>/
    task.json        проверенное задание
    decision.json    маршрут, основания, модель
    order_v1.json …  наряды (версии)
    returns/         возвраты исполнителя
    result.json      итог по схеме result.schema.json
    run.json         состояние, worktree, базовая точка, команды
    journal.jsonl    журнал без текстов запросов и ответов
    report.md        технический отчёт
    metrics.json     расход, длительность, модели, возвраты, успех
    diff.patch       изменения изолированной ветки (только если есть изменения)
    task_source.md   исходный файл задания из inbox
```

Каталоги по умолчанию: `<проект>_agent_runs` и `<проект>_agent_worktrees` рядом с проектом, **вне** него. Переопределяются `MES_AGENT_RUNS_DIR`, `MES_AGENT_WORKTREES_DIR`, аргументами `--runs-dir`, `--worktrees-dir`.

## 6. Бюджет

- Бюджет задаётся на неделю для каждого API-ключа: `MES_AGENT_WEEKLY_BUDGET_USD` или `--budget-usd` (по умолчанию 2,00 $).
- Учёт в `budget.json`: неделя ISO, израсходованная сумма, число вызовов, последняя модель. Ключ API в файл не пишется.
- 80 % — предупреждение в журнал (`budget.warning`), работа продолжается.
- 100 % — новые вызовы моделей не выполняются (`budget_exhausted`, код выхода 4); уже начатые проверки доводятся до отчёта.
- Дополнительно действует бюджет задания `budget_usd` из контракта — граница расхода на одну задачу.

## 7. Журнал и метрики

`journal.jsonl` — одна JSON-строка на событие. Полный перечень:

- запуск и проверка: `run.created`, `task.validated`, `readonly.context`, `task.rejected`, `route.decided`, `run.duplicate`, `run.manual_confirmation_required`;
- изоляция и наряд: `worktree.created`, `worktree.committed`, `order.created`, `order.revised`;
- модели: `model.called`, `model.error`, `model.retry`, `model.switched`;
- исполнитель: `executor.done`, `executor.return`, `executor.blocked`;
- проверки и бюджет: `verifier.checks`, `budget.warning`, `budget.blocked`;
- остановки и итог: `run.stopped`, `run.max_returns`, `run.missing_context`, `run.completed`, `run.failed`, `run.dry_run`, `run.dry_run_finished`.

`readonly.context` фиксирует только пути read-only файлов (`files_count`, `detail`), содержимое не журналируется. `run.missing_context` пишет код причины, число возвратов и стоимость; полный список недостающих путей — в `returns/return_N.json` и `report.md` (MES-D237).

Пробный прогон (`--dry-run`) не считается провалом: он пишет `run.dry_run`, затем `run.dry_run_finished`, в `metrics.json` поле `success` равно `null`, и задание не регистрируется в `index.json` (повторный запуск не блокируется) — MES-D231.

Поля записи закрыты схемой `schemas/journal.schema.json`: `ts`, `event`, `task_id`, `model`, `purpose`, `cost_usd`, `tokens_in`, `tokens_out`, `prompt_chars`, `response_chars`, `status`, `reason`, `error_code`, `attempt`, `returns`, `rounds`, `checks_total`, `checks_failed`, `duration_seconds`, `detail`. Полные тексты запросов и ответов, ключи и ПД в журнал попасть не могут: поле не разрешено схемой, а верификатор проверяет журнал по схеме.

`metrics.json` до оценки эффективности: стоимость, длительность, модели, число возвратов и кругов, успешность, изменения после проверки, необходимость подтверждения, причина остановки.

## 8. Верификатор

Проверки без модели (каждая — отдельная запись в `checks`):

| Проверка | Что ловит |
|---|---|
| `contract_schema`, `plan_schema`, `result_schema` | несоответствие контрактов схемам |
| `journal_schema` | посторонние поля в журнале, полные тексты |
| `changed_files` | отсутствие изменений там, где они обязательны |
| `allowlist` | файлы вне разрешённого списка |
| `read_files_unchanged` | изменение read-only файла из `read_files` (MES-D236) |
| `tests_untouched` | изменение существующих тестов (новые тесты добавлять можно) |
| `outside_worktree` | изменения в основной копии проекта (ветка, HEAD, рабочее дерево) |
| `diff_check` | `git diff --check`: пробельные ошибки и конфликтные маркеры |
| `commands_allowed` | команды вне allowlist |
| `tests_passed` | неуспешные команды, отсутствие прогона тестов там, где он обязателен |
| `db_migrations_naming`, `db_migrations_sequence` | имена и нумерация миграций |
| `no_secrets` | ключи, токены, телефоны, email и номера карт в изменениях и отчётах |
| `forbidden_git_ops` | merge, tag, push, reset, rebase, clean |

Успех — только при выполнении **всех** проверок. Верификатор не является моделью и не может быть «убеждён» ответом исполнителя.

## 9. CLI

```powershell
# проверить контракт без запуска моделей
.\.venv\Scripts\python.exe -m _tools.agent validate-task C:\путь\задание.md

# показать маршрут и основания (модель не вызывается)
.\.venv\Scripts\python.exe -m _tools.agent route C:\путь\задание.md

# пробный прогон: только маршрут и отчёт, без моделей и ветки
.\.venv\Scripts\python.exe -m _tools.agent run C:\путь\задание.md --dry-run

# прогон в Assisted-режиме
.\.venv\Scripts\python.exe -m _tools.agent run C:\путь\задание.md --budget-usd 2.00 --max-rounds 3

# прогон с mock-транспортом (без сети)
.\.venv\Scripts\python.exe -m _tools.agent run C:\путь\задание.md --mock

# проверить сохранённый прогон
.\.venv\Scripts\python.exe -m _tools.agent verify C:\Users\user\MES_agent_runs\<task_id>

# очистить данные старше 15 дней
.\.venv\Scripts\python.exe -m _tools.agent cleanup --older-than 15d

# обработать файлы из папки inbox
.\.venv\Scripts\python.exe -m _tools.agent inbox --limit 5
```

Коды выхода: `0` — успех или пробный прогон; `1` — прогон или проверка не прошли; `2` — некорректное задание (модели не вызывались); `3` — нужно подтверждение внешних действий; `4` — недельный бюджет исчерпан; `5` — нехватка контекста: нужны `read_files`, сильная модель не вызывалась (MES-D237).

## 10. Assisted-режим

После успешной проверки оркестратор фиксирует изменения в изолированной ветке `auto/<task_id>`, формирует `diff.patch` и `report.md`, показывает список файлов и результаты тестов. Если изменений нет, `diff.patch` не создаётся: `result.json` оставляет поле `assisted.diff` пустым, а `report.md` пишет «diff не сформирован: изменений нет» (MES-D238). Дальше — только по решению пользователя. Автоматических merge, tag и push нет: операции запрещены в `workspace.assert_git_allowed`, а их появление в журнале или командах ловится верификатором.

`--dry-run` и `--mock` позволяют проверить контур без расходов: первый не создаёт ветку и не вызывает модели, второй подменяет вызовы заготовленными ответами (`llm.demo_responses`).

## 11. Очистка данных

`retention.cleanup` удаляет старше 15 дней журналы запусков, `decision.json`, наряды, возвраты, отчёты и метрики; пустой после очистки каталог прогона удаляется. В `retention.log` пишутся только дата, срок и количества по категориям — без содержимого заданий, запросов, ответов и ПД. Каталоги `inbox` и `rejected` очисткой не затрагиваются.

## 12. Безопасность

- Основная копия проекта не изменяется: все правки — в worktree вне проекта; состояние до и после сверяется (`outside_worktree`).
- `merge`, `tag`, `push`, `reset`, `rebase`, `clean` запрещены в `workspace.assert_git_allowed`.
- Ключи API — только в `.env` (в `.gitignore`) или переменной окружения; в журнал, отчёт и `budget.json` не попадают.
- Модели не получают `data/`, `secrets.bin`, реальные базы, резервные копии и реальные ПД: задания с ПД блокируются, защищённые пути не читаются адаптером.
- Полные тексты запросов и ответов не сохраняются; журнал и отчёты проверяются на секреты и телефоны.

## 13. Ограничения текущей реализации

1. Разбор front matter ограничен плоскими полями и списками: строка с отступом, не являющаяся элементом списка, даёт ошибку `nested_mapping` (MES-D232); вложенные словари не поддерживаются, поэтому исказить смысл задания вложенной структурой нельзя.
2. Проверка JSON-схем — подмножество draft-07 (`type`, `required`, `properties`, `additionalProperties`, `items`, `enum`, `const`, `minItems`, `minLength`, `minimum`, `maximum`, `pattern`).
3. Команды исполняются с `shell=True` в worktree; разрешены только строки из allowlist задания.
4. Worktree после прогона не удаляется автоматически — он нужен для просмотра изменений; удаление выполняется явно (`workspace.remove_worktree`).
5. Переключение модели реализовано для исполнителя (резерв из конфигурации); при постоянной ошибке сильной модели задача останавливается.
6. Оценка экономической эффективности схемы не проводилась: журнал и метрики собираются, решение о пересмотре правил — за пользователем.
7. Существование read-only файлов проверяется при чтении контекста, а не при проверке контракта: отсутствующий файл передаётся модели строкой «файл отсутствует в исходном состоянии», и исполнитель возвращает `missing_context` вместо выдумывания содержимого (MES-D236, MES-D237).

## 14. Проверки

```powershell
.\.venv\Scripts\python.exe -m pytest -q                                  # весь набор MES
.\.venv\Scripts\python.exe -m pytest -q tests/test_agent_orchestrator.py # полный цикл
.\.venv\Scripts\python.exe -m pytest -q tests/test_agent_verifier.py     # арбитр
.\.venv\Scripts\python.exe -m pytest -q tests/test_agent_cli.py          # команды CLI
```

Все тесты работают без сети и без реальных ключей: транспорты моделей подменяются `MockTransport`, временные репозитории создаются в `tmp_path`.


