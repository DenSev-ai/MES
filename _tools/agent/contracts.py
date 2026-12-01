"""Контракт задания: разбор front matter, проверка полей и JSON-схемы.

Поддерживается YAML-подобный front matter (ограниченное подмножество без
вложенных словарей) и JSON-документ целиком. Внешние библиотеки не
используются: в требованиях проекта нет PyYAML и jsonschema (NFR-11), поэтому
разбор и проверка схемы выполнены минимально достаточным кодом.

Правила (раздел 5 задания):
- `task_id` уникален, `task_type` обязателен;
- allowlist не может быть пустым для задания, меняющего файлы;
- задания с реальными ПД блокируются;
- задания с внешними действиями требуют ручного подтверждения;
- неизвестные поля не меняют смысл задания молча — это ошибка;
- некорректная схема даёт понятную ошибку без запуска моделей.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

TASK_TYPES = (
    "monitoring",
    "planning",
    "coding",
    "testing",
    "campaign",
    "reporting",
    "maintenance",
)
PRIORITIES = ("urgent", "normal", "low")
FILE_CHANGING_TYPES = ("coding", "testing", "maintenance")

REQUIRED_FIELDS = (
    "task_id",
    "task_type",
    "priority",
    "objective",
    "files_allowlist",
    "commands_allowlist",
    "acceptance",
    "budget_usd",
    "max_rounds",
)
OPTIONAL_BOOLEAN_FIELDS = (
    "touches_db",
    "security",
    "new_surface",
    "ambiguous",
    "external_actions",
    "cross_module",
)
TASK_FIELDS = REQUIRED_FIELDS + OPTIONAL_BOOLEAN_FIELDS + (
    "previous_failures",
    "read_files",
)

TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
MAX_OBJECTIVE_CHARS = 500
MAX_ACCEPTANCE_ITEMS = 20
MAX_BUDGET_USD = 50.0
MAX_ROUNDS_LIMIT = 5

# Защищённые пути по умолчанию: правила проекта, решения, стандарт и данные.
DEFAULT_DENIED_PATHS = (
    ".clinerules",
    "VIBE_CODING_STANDARD.docx",
    "docs/DECISIONS.md",
    "docs/ARCHIVE.md",
    "SPECIFICATION.md",
    "ARCHITECTURE.md",
    "secrets.bin",
)
DEFAULT_DENIED_PREFIXES = ("data/", ".venv/", ".git/", ".env", "backups")

# Read-only контекст (MES-D236, дефект D-9): справочные файлы передаются модели,
# но менять их нельзя. Для чтения запрещены секретные каталоги, базы, дампы,
# резервные копии и ключи — даже если путь не входит в allowlist изменений.
READ_ONLY_DENIED_PREFIXES = (
    "data/",
    "data_test",
    "backups/",
    "backup/",
    "secrets/",
    "secret/",
    ".git/",
    ".venv/",
    ".env",
)
READ_ONLY_DENIED_NAMES = ("secrets.bin", ".env")
READ_ONLY_DENIED_SUFFIXES = (
    ".db",
    ".sqlite",
    ".sqlite3",
    ".db3",
    ".bak",
    ".backup",
    ".dump",
    ".bin",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".env",
)

DEFAULT_ALLOWED_COMMANDS = (
    "python -m pytest",
    ".venv/Scripts/python.exe -m pytest",
    "python -m compileall",
    "git diff --check",
)
FORBIDDEN_COMMAND_MARKERS = (
    " git push",
    "git push",
    "git merge",
    "git tag",
    "git reset",
    "git rebase",
    "git clean",
    "rm -rf",
    "remove-item",
    "del /",
    "drop table",
    "shutdown",
    "format ",
)

# --- проверки персональных данных и секретов ------------------------------

PHONE_RE = re.compile(
    r"(?:(?:\+7|8)\s*[\(\-]?\s*\d{3}\s*[\)\-]?\s*\d{3}\s*[\-]?\s*\d{2}\s*[\-]?\s*\d{2})"
    r"|(?<![\d+])\+?\d{10,15}(?!\d)"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
CARD_RE = re.compile(r"\b\d{4}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b")
FIO_RE = re.compile(r"\b[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}\b")

SECRET_RE = re.compile(
    r"(?i)(sk-[A-Za-z0-9]{16,}"
    r"|bearer\s+[A-Za-z0-9._\-]{16,}"
    r"|api[_-]?key\s*[:=]\s*\S{8,}"
    r"|password\s*[:=]\s*\S{4,}"
    r"|passphrase\s*[:=]\s*\S{4,})"
)

EXTERNAL_ACTION_MARKERS = (
    "опубликова",
    "разместить",
    "размеща",
    "разосла",
    "рассылк",
    "отправить клиент",
    "позвонить",
    "telegram",
    "телеграм",
    "smtp",
    "рекламн",
    "git push",
    "push в",
)


@dataclass(frozen=True)
class Issue:
    """Понятная ошибка контракта с машинным кодом."""

    code: str
    message: str
    field_name: str | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"code": self.code, "message": self.message}
        if self.field_name:
            payload["field"] = self.field_name
        return payload

    def __str__(self) -> str:  # pragma: no cover - удобство отчётов
        where = f" [{self.field_name}]" if self.field_name else ""
        return f"{self.code}{where}: {self.message}"


@dataclass
class ValidationResult:
    """Результат проверки задания. Модели не вызываются, если `ok` = False."""

    ok: bool
    contract: "TaskContract | None" = None
    errors: tuple[Issue, ...] = ()
    warnings: tuple[Issue, ...] = ()

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "ok": self.ok,
            "errors": [issue.as_dict() for issue in self.errors],
            "warnings": [issue.as_dict() for issue in self.warnings],
        }
        payload["contract"] = self.contract.to_dict() if self.contract else None
        return payload


class TaskParseError(ValueError):
    """Ошибка разбора файла задания (front matter или JSON)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def extract_json_block(text: str) -> Any:
    """Достаёт первый JSON-объект из ответа модели (допускается обрамление ```).

    Полный текст ответа не сохраняется и не журналируется.
    """
    if not text or not text.strip():
        raise TaskParseError("empty_response", "Ответ модели пуст")
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise TaskParseError("bad_json", "В ответе нет JSON-объекта")
    try:
        return json.loads(cleaned[start : end + 1])
    except ValueError as exc:
        raise TaskParseError("bad_json", f"JSON не разобран: {exc}") from exc



# --- разбор файла задания -------------------------------------------------


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    for index, char in enumerate(line):
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double:
            if index == 0 or line[index - 1] == " ":
                return line[:index].rstrip()
    return line.rstrip()


def _split_inline(inner: str) -> list[str]:
    items: list[str] = []
    current = ""
    in_single = False
    in_double = False
    for char in inner:
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        if char == "," and not in_single and not in_double:
            items.append(current)
            current = ""
            continue
        current += char
    if current.strip():
        items.append(current)
    return items


def _parse_scalar(raw: str) -> Any:
    """Скаляр front matter: строка, число или признак. Словари не поддерживаются."""
    value = raw.strip()
    if value == "":
        return ""
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        return [_parse_scalar(item) for item in _split_inline(inner)] if inner else []
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    lowered = value.lower()
    if lowered in ("true", "yes", "да"):
        return True
    if lowered in ("false", "no", "нет"):
        return False
    if lowered in ("null", "none", "~"):
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value.replace(",", "."))
    except ValueError:
        return value


def parse_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """Разбор YAML-подобного front matter между `---`; возвращает поля и текст.

    Поддерживаются `key: значение`, `key: [a, b]` и список `- пункт` под ключом.
    Вложенные словари не поддерживаются осознанно: контракт задания плоский,
    и молчаливое искажение вложенной структуры недопустимо.
    """
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.lstrip().startswith("---"):
        raise TaskParseError(
            "no_front_matter",
            "Нет front matter: файл должен начинаться с --- (YAML) или быть JSON-объектом",
        )
    lines = normalized.split("\n")
    start = next(index for index, line in enumerate(lines) if line.strip() == "---")
    closing = None
    for index in range(start + 1, len(lines)):
        if lines[index].strip() in ("---", "..."):
            closing = index
            break
    if closing is None:
        raise TaskParseError("no_front_matter", "Front matter не закрыт строкой ---")
    block = lines[start + 1 : closing]
    body = "\n".join(lines[closing + 1 :]).strip()

    data: dict[str, Any] = {}
    current_key: str | None = None
    for raw_line in block:
        line = _strip_comment(raw_line)
        if not line.strip():
            continue
        stripped = line.strip()
        if stripped.startswith("- "):
            if current_key is None:
                raise TaskParseError("bad_yaml", "Элемент списка без ключа")
            if not isinstance(data.get(current_key), list):
                if data.get(current_key) in ("", None):
                    data[current_key] = []
                else:
                    raise TaskParseError(
                        "bad_yaml", f"Ключ {current_key} уже имеет непустое значение"
                    )
            data[current_key].append(_parse_scalar(stripped[2:]))
            continue
        if line[:1] in (" ", "\t"):
            raise TaskParseError(
                "nested_mapping",
                "Вложенные словари во front matter не поддерживаются: "
                f"строка с отступом «{stripped[:40]}»",
            )
        if ":" not in stripped:
            raise TaskParseError("bad_yaml", f"Строка без ключа: {stripped[:60]}")
        key, _, value = stripped.partition(":")
        key = key.strip()
        if not key:
            raise TaskParseError("bad_yaml", "Пустой ключ в front matter")
        if key in data:
            raise TaskParseError("duplicate_field", f"Поле {key} задано дважды")
        parsed = _parse_scalar(value)
        data[key] = parsed
        current_key = key if parsed == "" else None
    return data, body


def parse_task_document(text: str) -> tuple[dict[str, Any], str]:
    """Читает задание: JSON-документ целиком или YAML front matter с телом."""
    normalized = (text or "").lstrip()
    if normalized.startswith("{"):
        try:
            data = json.loads(normalized)
        except ValueError as exc:
            raise TaskParseError("bad_json", f"JSON задания не разобран: {exc}") from exc
        if not isinstance(data, dict):
            raise TaskParseError("bad_json", "JSON задания должен быть объектом")
        body = str(data.get("body") or "")
        payload = {key: value for key, value in data.items() if key != "body"}
        return payload, body
    return parse_front_matter(text)


def read_task_document(path: Path | str) -> tuple[dict[str, Any], str, str]:
    """Читает файл задания и возвращает (поля, тело, исходный путь)."""
    file_path = Path(path)
    if not file_path.is_file():
        raise TaskParseError("not_found", f"Файл задания не найден: {file_path}")
    text = file_path.read_text(encoding="utf-8", errors="replace")
    data, body = parse_task_document(text)
    return data, body, str(file_path)


def _quote(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if not text or re.search(r"[:#\[\]{}]", text) or text.strip() != text:
        return '"' + text.replace('"', '\\"') + '"'
    return text


def render_front_matter(data: dict[str, Any]) -> str:
    """Собирает front matter из полей задания (для тестов и демонстраций)."""
    order = [name for name in TASK_FIELDS if name in data]
    order += [name for name in data if name not in order]
    lines = ["---"]
    for name in order:
        value = data[name]
        if isinstance(value, (list, tuple)):
            if not value:
                lines.append(f"{name}: []")
                continue
            lines.append(f"{name}:")
            lines.extend(f"  - {_quote(item)}" for item in value)
        else:
            lines.append(f"{name}: {_quote(value)}")
    lines.append("---")
    return "\n".join(lines)


# --- контракт задания -----------------------------------------------------


@dataclass(frozen=True)
class TaskContract:
    """Проверенное задание. Ни одно поле не меняет смысл молча."""

    task_id: str
    task_type: str
    priority: str
    objective: str
    files_allowlist: tuple[str, ...] = ()
    read_files: tuple[str, ...] = ()
    commands_allowlist: tuple[str, ...] = ()
    acceptance: tuple[str, ...] = ()
    budget_usd: float = 0.0
    max_rounds: int = 1
    touches_db: bool = False
    security: bool = False
    new_surface: bool = False
    ambiguous: bool = False
    external_actions: bool = False
    cross_module: bool = False
    previous_failures: int = 0
    source: str = ""
    body: str = ""
    warnings: tuple[Issue, ...] = field(default_factory=tuple)

    @property
    def changes_files(self) -> bool:
        """Задание меняет файлы проекта (тогда allowlist обязателен)."""
        return self.task_type in FILE_CHANGING_TYPES

    @property
    def requires_manual_confirmation(self) -> bool:
        """Внешние действия выполняются только после подтверждения пользователя."""
        return self.external_actions

    @property
    def test_commands(self) -> tuple[str, ...]:
        return tuple(cmd for cmd in self.commands_allowlist if "pytest" in cmd.lower())

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "priority": self.priority,
            "objective": self.objective,
            "files_allowlist": list(self.files_allowlist),
            "read_files": list(self.read_files),
            "commands_allowlist": list(self.commands_allowlist),
            "acceptance": list(self.acceptance),
            "budget_usd": self.budget_usd,
            "max_rounds": self.max_rounds,
            "flags": {
                "touches_db": self.touches_db,
                "security": self.security,
                "new_surface": self.new_surface,
                "ambiguous": self.ambiguous,
                "external_actions": self.external_actions,
                "cross_module": self.cross_module,
                "previous_failures": self.previous_failures,
            },
            "source": self.source,
            "body": self.body,
            "requires_manual_confirmation": self.requires_manual_confirmation,
        }

    def summary(self) -> dict[str, object]:
        """Краткая сводка без текста задания (для отчёта и журнала)."""
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "priority": self.priority,
            "files": len(self.files_allowlist),
            "read_files": len(self.read_files),
            "commands": len(self.commands_allowlist),
            "acceptance": len(self.acceptance),
            "budget_usd": self.budget_usd,
            "max_rounds": self.max_rounds,
            "requires_manual_confirmation": self.requires_manual_confirmation,
        }


# --- проверки содержимого задания ----------------------------------------


def scan_personal_data(text: str) -> tuple[str, ...]:
    """Возвращает сработавшие правила ПД; пустой кортеж — данные не найдены."""
    rules: list[str] = []
    if PHONE_RE.search(text):
        rules.append("телефон")
    if EMAIL_RE.search(text):
        rules.append("email")
    if CARD_RE.search(text):
        rules.append("номер карты")
    if FIO_RE.search(text):
        rules.append("фамилия, имя, отчество")
    return tuple(rules)


def contains_secret(text: str) -> bool:
    """Признак ключа, токена или пароля в тексте задания."""
    return bool(SECRET_RE.search(text or ""))


def detect_external_actions(text: str) -> tuple[str, ...]:
    """Маркеры внешних действий, требующих подтверждения пользователя."""
    lowered = (text or "").lower()
    return tuple(marker for marker in EXTERNAL_ACTION_MARKERS if marker in lowered)


def _as_str_list(value: Any, field_name: str, errors: list[Issue]) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value.strip(),) if value.strip() else ()
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for item in value:
            if not isinstance(item, (str, int, float)):
                errors.append(
                    Issue("bad_type", f"Поле {field_name} должно содержать строки", field_name)
                )
                return ()
            text = str(item).strip()
            if text:
                items.append(text)
        return tuple(items)
    errors.append(Issue("bad_type", f"Поле {field_name} должно быть списком", field_name))
    return ()


def _path_problem(path: str, adapter: Any | None) -> str | None:
    """Проверка одного пути allowlist. Возвращает код ошибки или None."""
    if not path:
        return "empty_path"
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        return "absolute_path"
    if ".." in Path(normalized).parts:
        return "path_traversal"
    checker = getattr(adapter, "validate_path", None)
    if callable(checker):
        problem = checker(normalized)
        if problem:
            return str(problem)
        return None
    if normalized in DEFAULT_DENIED_PATHS:
        return "denied_path"
    if any(normalized.startswith(prefix) for prefix in DEFAULT_DENIED_PREFIXES):
        return "denied_path"
    return None


def _read_path_problem(path: str, adapter: Any | None) -> str | None:
    """Проверка пути read-only файла: справочный контекст без секретов и данных.

    Read-only файл не является файлом изменения, но его содержимое уходит
    модели. Поэтому запрещены не только пути allowlist-политики, но и
    секретные каталоги, базы, дампы, резервные копии и файлы ключей.
    """
    problem = _path_problem(path, adapter)
    if problem:
        return problem
    normalized = str(path).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    lowered = normalized.lower()
    name = Path(lowered).name
    parents = {part for part in Path(lowered).parts[:-1]}
    if name in READ_ONLY_DENIED_NAMES or name.startswith(".env."):
        return "denied_secret_path"
    if parents & {"secrets", "secret", "backups", "backup", "data", "data_test"}:
        return "denied_secret_path"
    if any(lowered.startswith(prefix) for prefix in READ_ONLY_DENIED_PREFIXES):
        return "denied_secret_path"
    if any(lowered.endswith(suffix) for suffix in READ_ONLY_DENIED_SUFFIXES):
        return "denied_secret_path"
    return None


def _command_problem(command: str, adapter: Any | None) -> str | None:
    """Проверка одной команды allowlist. Возвращает код ошибки или None."""
    normalized = " ".join(command.lower().split())
    if not normalized:
        return "empty_command"
    for marker in FORBIDDEN_COMMAND_MARKERS:
        if marker in normalized:
            return "forbidden_command"
    allowed: Iterable[str]
    prefixes = getattr(adapter, "allowed_command_prefixes", None)
    if callable(prefixes):
        allowed = prefixes()
    else:
        allowed = DEFAULT_ALLOWED_COMMANDS
    prepared = [prefix.lower().replace("\\", "/") for prefix in allowed]
    candidate = normalized.replace("\\", "/")
    if not any(candidate.startswith(prefix) for prefix in prepared):
        return "command_not_allowed"
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace(",", "."))
        except ValueError:
            return None
    return None


def validate_task(
    data: dict[str, Any],
    *,
    body: str = "",
    source: str = "",
    existing_ids: Iterable[str] = (),
    adapter: Any | None = None,
) -> ValidationResult:
    """Полная проверка задания до запуска моделей (раздел 5 задания)."""
    errors: list[Issue] = []
    warnings: list[Issue] = []

    if not isinstance(data, dict):
        return ValidationResult(
            False, None, (Issue("bad_document", "Задание должно быть объектом"),), ()
        )

    for name in sorted(data):
        if name not in TASK_FIELDS:
            errors.append(
                Issue(
                    "unknown_field",
                    f"Неизвестное поле «{name}»: перечень полей закрыт, смысл задания не меняется молча",
                    name,
                )
            )

    for name in REQUIRED_FIELDS:
        value = data.get(name)
        if value is None or value == "":
            errors.append(
                Issue("missing_field", f"Обязательное поле «{name}» не заполнено", name)
            )

    task_id = str(data.get("task_id") or "").strip()
    if task_id and not TASK_ID_RE.match(task_id):
        errors.append(
            Issue(
                "bad_task_id",
                "task_id: строчные латинские буквы, цифры, точка, дефис или подчёркивание, 3–64 символа",
                "task_id",
            )
        )
    known = {str(item) for item in existing_ids}
    if task_id and task_id in known:
        errors.append(
            Issue("duplicate_task_id", f"Задание {task_id} уже зарегистрировано", "task_id")
        )

    task_type = str(data.get("task_type") or "").strip()
    if task_type and task_type not in TASK_TYPES:
        errors.append(
            Issue(
                "bad_task_type",
                f"task_type должен быть одним из: {', '.join(TASK_TYPES)}",
                "task_type",
            )
        )
    priority = str(data.get("priority") or "").strip()
    if priority and priority not in PRIORITIES:
        errors.append(
            Issue(
                "bad_priority",
                f"priority должен быть одним из: {', '.join(PRIORITIES)}",
                "priority",
            )
        )

    objective = str(data.get("objective") or "").strip()
    if objective and len(objective) > MAX_OBJECTIVE_CHARS:
        errors.append(
            Issue(
                "objective_too_long",
                f"objective длиннее {MAX_OBJECTIVE_CHARS} символов",
                "objective",
            )
        )

    files = _as_str_list(data.get("files_allowlist"), "files_allowlist", errors)
    read_files = _as_str_list(data.get("read_files"), "read_files", errors)
    commands = _as_str_list(data.get("commands_allowlist"), "commands_allowlist", errors)
    acceptance = _as_str_list(data.get("acceptance"), "acceptance", errors)

    changes_files = task_type in FILE_CHANGING_TYPES
    if changes_files and not files:
        errors.append(
            Issue(
                "empty_allowlist",
                f"Задание типа {task_type} меняет файлы: files_allowlist не может быть пустым",
                "files_allowlist",
            )
        )
    for path in files:
        problem = _path_problem(path, adapter)
        if problem:
            errors.append(
                Issue(
                    problem,
                    f"Путь «{path}» запрещён для изменений ({problem})",
                    "files_allowlist",
                )
            )
    for command in commands:
        problem = _command_problem(command, adapter)
        if problem:
            errors.append(
                Issue(
                    problem,
                    f"Команда «{command}» запрещена ({problem})",
                    "commands_allowlist",
                )
            )

    # Read-only контекст (MES-D236): пути только внутри проекта, без секретов,
    # данных, баз и резервных копий; такие файлы не входят в allowlist изменений.
    for path in read_files:
        problem = _read_path_problem(path, adapter)
        if problem:
            errors.append(
                Issue(
                    problem,
                    f"Путь «{path}» запрещён для чтения ({problem})",
                    "read_files",
                )
            )
    both = sorted(set(read_files) & set(files))
    if both:
        errors.append(
            Issue(
                "read_file_in_allowlist",
                "Файл не может быть одновременно read-only и разрешённым для изменения: "
                + ", ".join(both),
                "read_files",
            )
        )

    if not acceptance:
        errors.append(Issue("empty_acceptance", "acceptance не может быть пустым", "acceptance"))
    if len(acceptance) > MAX_ACCEPTANCE_ITEMS:
        errors.append(
            Issue(
                "too_many_acceptance",
                f"Критериев приёмки больше {MAX_ACCEPTANCE_ITEMS}",
                "acceptance",
            )
        )

    budget = _number(data.get("budget_usd"))
    budget = _number(data.get("budget_usd"))
    if budget is None or budget <= 0 or budget > MAX_BUDGET_USD:
        errors.append(
            Issue(
                "bad_budget",
                f"budget_usd должен быть числом больше 0 и не больше {MAX_BUDGET_USD:g}",
                "budget_usd",
            )
        )
    rounds_value = data.get("max_rounds")
    rounds = (
        rounds_value
        if isinstance(rounds_value, int) and not isinstance(rounds_value, bool)
        else None
    )
    if rounds is None or not 1 <= rounds <= MAX_ROUNDS_LIMIT:
        errors.append(
            Issue(
                "bad_max_rounds",
                f"max_rounds должен быть целым числом от 1 до {MAX_ROUNDS_LIMIT}",
                "max_rounds",
            )
        )

    flags: dict[str, bool] = {}
    for name in OPTIONAL_BOOLEAN_FIELDS:
        value = data.get(name, False)
        if not isinstance(value, bool):
            errors.append(Issue("bad_type", f"Поле {name} должно быть true или false", name))
            value = False
        flags[name] = value

    failures_value = data.get("previous_failures", 0)
    failures_ok = isinstance(failures_value, int) and not isinstance(failures_value, bool)
    failures = failures_value if failures_ok else 0
    if not failures_ok or failures < 0:
        errors.append(
            Issue(
                "bad_type",
                "previous_failures должен быть целым числом ≥ 0",
                "previous_failures",
            )
        )
        failures = 0

    scan_text = "\n".join((objective, body, *acceptance))
    pii_rules = scan_personal_data(scan_text)
    if pii_rules:
        errors.append(
            Issue(
                "personal_data_detected",
                "В задании найдены персональные данные ("
                + ", ".join(pii_rules)
                + "): задание блокируется, работа — только на вымышленных данных",
                "objective",
            )
        )
    if contains_secret(scan_text):
        errors.append(
            Issue(
                "secret_detected",
                "В задании найдены ключ, токен или пароль: они не передаются моделям и не хранятся",
                "body",
            )
        )

    external_markers = detect_external_actions(scan_text)
    external = flags["external_actions"] or bool(external_markers)
    if external:
        warnings.append(
            Issue(
                "external_actions",
                "Задание содержит внешние действия: запуск только с подтверждением пользователя"
                + (f" ({', '.join(external_markers)})" if external_markers else ""),
                "external_actions",
            )
        )

    if (
        changes_files
        and not any("pytest" in cmd.lower() for cmd in commands)
        and not any(path.startswith("tests/") or "/test_" in path for path in files)
    ):
        warnings.append(
            Issue(
                "no_verifiable_tests",
                "Нет проверяемых тестов: маршрут будет передан сильной модели",
                "commands_allowlist",
            )
        )

    contract: TaskContract | None = None
    if not errors:
        contract = TaskContract(
            task_id=task_id,
            task_type=task_type,
            priority=priority,
            objective=objective,
            files_allowlist=files,
            read_files=read_files,
            commands_allowlist=commands,
            acceptance=acceptance,
            budget_usd=float(budget or 0.0),
            max_rounds=int(rounds or 1),
            touches_db=flags["touches_db"],
            security=flags["security"],
            new_surface=flags["new_surface"],
            ambiguous=flags["ambiguous"],
            external_actions=external,
            cross_module=flags["cross_module"],
            previous_failures=failures,
            source=source,
            body=body,
            warnings=tuple(warnings),
        )
    return ValidationResult(not errors, contract, tuple(errors), tuple(warnings))


def load_task(
    path: Path | str,
    *,
    existing_ids: Iterable[str] = (),
    adapter: Any | None = None,
) -> ValidationResult:
    """Читает и проверяет файл задания. Ошибки разбора — понятный `Issue`."""
    try:
        data, body, source = read_task_document(path)
    except TaskParseError as exc:
        return ValidationResult(False, None, (Issue(exc.code, str(exc)),), ())
    return validate_task(
        data, body=body, source=source, existing_ids=existing_ids, adapter=adapter
    )


# --- минимальная проверка JSON-схем --------------------------------------

SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"

_TYPE_CHECKS: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list, tuple),
    "string": (str,),
    "number": (int, float),
    "integer": (int,),
    "boolean": (bool,),
    "null": (type(None),),
}


def load_schema(name: str, schema_dir: Path | None = None) -> dict[str, Any]:
    """Читает JSON-схему из `_tools/agent/schemas`."""
    directory = Path(schema_dir) if schema_dir else SCHEMA_DIR
    file_name = name if name.endswith(".json") else f"{name}.schema.json"
    path = directory / file_name
    if not path.is_file():
        raise TaskParseError("schema_not_found", f"Схема не найдена: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _type_ok(value: Any, expected: str) -> bool:
    if expected in ("number", "integer") and isinstance(value, bool):
        return False
    checks = _TYPE_CHECKS.get(expected)
    if checks is None:
        return True
    return isinstance(value, checks)


def validate_instance(instance: Any, schema: dict[str, Any], *, where: str = "") -> list[Issue]:
    """Проверка значения по подмножеству JSON Schema (draft-07).

    Поддержаны: type, required, properties, additionalProperties, items, enum,
    const, minItems, minLength, maximum, minimum, pattern.
    """
    issues: list[Issue] = []
    prefix = where or "value"

    expected = schema.get("type")
    if expected is not None:
        expected_types = expected if isinstance(expected, list) else [expected]
        if not any(_type_ok(instance, item) for item in expected_types):
            issues.append(
                Issue(
                    "schema_type",
                    f"{prefix}: ожидается тип {expected}, получено {type(instance).__name__}",
                    where or None,
                )
            )
            return issues

    if "const" in schema and instance != schema["const"]:
        issues.append(
            Issue(
                "schema_const",
                f"{prefix}: значение должно быть {schema['const']!r}",
                where or None,
            )
        )
    allowed = schema.get("enum")
    if isinstance(allowed, list) and instance not in allowed:
        issues.append(
            Issue(
                "schema_enum",
                f"{prefix}: допустимые значения — {', '.join(map(str, allowed))}",
                where or None,
            )
        )

    if isinstance(instance, str):
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and len(instance) < min_length:
            issues.append(
                Issue(
                    "schema_min_length",
                    f"{prefix}: строка короче {min_length} символов",
                    where or None,
                )
            )
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and not re.search(pattern, instance):
            issues.append(
                Issue("schema_pattern", f"{prefix}: не соответствует шаблону", where or None)
            )

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and instance < minimum:
            issues.append(Issue("schema_minimum", f"{prefix}: меньше {minimum}", where or None))
        if isinstance(maximum, (int, float)) and instance > maximum:
            issues.append(Issue("schema_maximum", f"{prefix}: больше {maximum}", where or None))

    if isinstance(instance, dict):
        for name in schema.get("required") or []:
            if name not in instance:
                issues.append(
                    Issue(
                        "schema_required",
                        f"{prefix}: отсутствует обязательное поле «{name}»",
                        name,
                    )
                )
        properties = schema.get("properties") or {}
        for name, value in instance.items():
            child = properties.get(name)
            if isinstance(child, dict):
                issues.extend(
                    validate_instance(value, child, where=f"{where}.{name}".strip("."))
                )
            elif schema.get("additionalProperties") is False:
                issues.append(
                    Issue("schema_additional", f"{prefix}: поле «{name}» не разрешено схемой", name)
                )

    if isinstance(instance, (list, tuple)):
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(instance) < min_items:
            issues.append(
                Issue("schema_min_items", f"{prefix}: элементов меньше {min_items}", where or None)
            )
        items = schema.get("items")
        if isinstance(items, dict):
            for index, value in enumerate(instance):
                issues.extend(
                    validate_instance(value, items, where=f"{where}[{index}]".strip("["))
                )
    return issues


def validate_document(
    instance: Any, schema_name: str, *, where: str = "", schema_dir: Path | None = None
) -> list[Issue]:
    """Проверка документа по именованной схеме пакета."""
    return validate_instance(instance, load_schema(schema_name, schema_dir), where=where)
