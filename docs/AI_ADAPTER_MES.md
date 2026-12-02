# AI_ADAPTER_MES — адаптер проекта и подключение второго проекта

**Статус:** реализовано в ветке `stage-ai-routing` (`_tools/agent/adapters/mes.py`, тесты `tests/test_agent_mes_adapter.py`). Первый проект — MES. Пакет `_tools/agent` не содержит путей MES: всё знание о проекте собрано в адаптере.

## 1. Зачем адаптер

Оркестратор универсален, но у каждого проекта свои правила: какие пути нельзя менять, какие команды проверки разрешены, где лежат миграции, какой каталог считается тестами. Адаптер отвечает на эти вопросы и объявляет версию API. Несовпадение версий — понятная ошибка (`adapter_incompatible`), а не тихая работа.

## 2. Контракт адаптера

Обязательные поля: `name`, `version`, `api_version`, `project_root`, `base_ref`, `test_root`, `code_roots`. Обязательные методы:

| Метод | Назначение |
|---|---|
| `denylist()` | перечень защищённых путей и префиксов |
| `validate_path(path)` | код ошибки для запрещённого пути или `None` |
| `allowed_command_prefixes()` | разрешённые команды проверки |
| `is_test_command(command)` | является ли команда прогоном тестов |
| `requires_test_command(contract)` | обязателен ли pytest для этого задания |
| `context_files(contract, worktree=None, limit_chars=4000)` | содержимое разрешённых файлов для моделей |
| `readonly_context_files(contract, worktree=None, limit_chars=2000)` | содержимое read-only файлов `read_files` (необязательный метод, MES-D236) |
| `schema_checks(worktree, contract)` | проверки миграций и схемы БД (`[(имя, ok, пояснение)]`) |

Дополнительно адаптер MES предоставляет `describe()` — описание для документации, отчёта и проверки совместимости.

Версия API пакета — `ADAPTER_API_VERSION = 1`, поддерживаемый диапазон — `SUPPORTED_ADAPTER_API = (1, 1)`. Совместимость проверяет `adapters.check_compatibility`, её вызывают `get_adapter` и CLI.

## 3. Адаптер MES

| Параметр | Значение |
|---|---|
| имя / версия | `mes` / `0.1.0` |
| базовая ветка | `main` |
| каталог тестов | `tests` |
| корни кода | `app/`, `tests/`, `_tools/`, `run_mes.py` |
| миграции | `app/infra/migrations` (шаблон `NNNN_name.sql`, нумерация подряд) |

Защищённые пути (`validate_path` → `protected_path`): `.clinerules`, `VIBE_CODING_STANDARD.docx`, `docs/DECISIONS.md`, `docs/ARCHIVE.md`, `docs/STAGE_LOG.md`, `SPECIFICATION.md`, `ARCHITECTURE.md`, `TEST_PLAN.md`. Это правила проекта, реестр решений и канон требований: их изменение — отдельное решение, а не правка исполнителя.

Запрещённые префиксы (`denied_path`): `data/`, `data_test*`, `backups*`, `.venv/`, `.git/`, `secrets*`. Реальные данные, резервные копии и секреты не читаются и не передаются моделям.

Read-only контекст (`readonly_context_files`, MES-D236): адаптер читает только пути из `read_files`, отклонённые `validate_path` пропускает, содержимое обрезается до 2 000 символов, отсутствующий файл передаётся пометкой «файл отсутствует в исходном состоянии». Дополнительно контракт задания запрещает для чтения `.env`, `secrets.bin`, `data/`, `data_test*`, `backups*`, `secrets*`, базы, дампы, резервные копии и файлы ключей (`denied_secret_path`) — такой путь отклоняется до вызова модели.

Разрешённые команды: `python -m pytest`, `.venv/scripts/python.exe -m pytest`, `python -m compileall`, `git diff --check`. Задание может использовать только их; остальное отклоняется при проверке контракта (`command_not_allowed`) или исполнителя.

`requires_test_command` возвращает `True`, если allowlist затрагивает код или тесты MES: такая задача обязана прогнать pytest, иначе верификатор не признает её успешной.

Проверки миграций (`schema_checks`) включаются, если у задания `touches_db: true`:

- `db_migrations_naming` — имена файлов соответствуют `NNNN_name.sql`;
- `db_migrations_sequence` — номера идут подряд от 1.

## 4. Пример задания для MES

```markdown
---
task_id: mes-groups-empty-check
task_type: coding
priority: normal
objective: Дополнить сервис групп проверкой пустого названия
files_allowlist:
  - app/services/groups.py
  - tests/test_groups.py
commands_allowlist:
  - python -m pytest -q tests/test_groups.py
acceptance:
  - pytest по tests/test_groups.py проходит
budget_usd: 1.00
max_rounds: 2
---

Пустое название направления отклоняется с понятной ошибкой.
```

Маршрут: `executor` (два файла, слои `app/services` и `tests`, pytest в командах). Если allowlist затрагивает `app/web` и `app/services` одновременно, роутер отдаёт задачу планировщику (`cross_module`).

## 5. Подключение второго проекта

1. Создать `_tools/agent/adapters/<project>.py` по образцу `mes.py`.
2. Объявить `name`, `version`, `api_version = ADAPTER_API_VERSION`, `project_root`, `base_ref`, `test_root`, `code_roots`, `migrations_dir`.
3. Описать защищённые пути и префиксы (`denylist`, `validate_path`).
4. Описать разрешённые команды и правило `requires_test_command`.
5. Реализовать `context_files` (только allowlist, только текст, с ограничением размера), при необходимости `readonly_context_files` (только `read_files`, без запрещённых путей) и `schema_checks` (или вернуть пустой список).
6. Зарегистрировать адаптер в `adapters._registry()`: `{"mes": MesAdapter, "<project>": <Project>Adapter}`.
7. Проверить совместимость: `python -m _tools.agent validate-task задание.md --adapter <project>`.
8. Написать тесты адаптера по образцу `tests/test_agent_mes_adapter.py`.

Скелет:

```python
from pathlib import Path

from ..config import ADAPTER_API_VERSION


class MyProjectAdapter:
    name = "myproject"
    version = "0.1.0"
    api_version = ADAPTER_API_VERSION
    test_root = "tests"
    code_roots = ("src/",)
    migrations_dir = None

    def __init__(self, project_root=None, *, base_ref="main"):
        self.project_root = Path(project_root or ".").resolve()
        self.base_ref = base_ref

    def denylist(self):
        return ("docs/DECISIONS.md", "data/*")

    def validate_path(self, path):
        return "protected_path" if path == "docs/DECISIONS.md" else None

    def allowed_command_prefixes(self):
        return ("python -m pytest",)

    def is_test_command(self, command):
        return "pytest" in command.lower()

    def requires_test_command(self, contract):
        return any(path.startswith("src/") for path in contract.files_allowlist)

    def context_files(self, contract, *, worktree=None, limit_chars=4000):
        base = Path(worktree) if worktree is not None else self.project_root
        result = {}
        for path in contract.files_allowlist:
            target = base / path
            if target.is_file() and not self.validate_path(path):
                result[path] = target.read_text(encoding="utf-8")[:limit_chars]
        return result

    def schema_checks(self, worktree, contract):
        return []
```

## 6. Совместимость и версионирование

- Пакет использует семантическое версионирование (`AGENT_VERSION = "0.1.0"`).
- Адаптер объявляет `api_version`; пакет поддерживает диапазон `SUPPORTED_ADAPTER_API`.
- Изменение контракта адаптера (новый обязательный метод, изменение семантики) повышает `ADAPTER_API_VERSION` и расширяет поддерживаемый диапазон: старые адаптеры перестают тихо работать и получают ошибку с понятным текстом.
- Несовместимость проверяется в `check_compatibility` и в CLI (код выхода 2).

## 7. Что адаптер не делает

Адаптер не вызывает моделей, не решает, что считать успехом, не пишет журнал и не создаёт worktree. Это работа планировщика, исполнителя, верификатора и оркестратора. Такое разделение позволяет подключить новый проект, не меняя ни одной строки общего кода.

