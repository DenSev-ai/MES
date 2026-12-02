"""Планировщик: сильная модель выпускает версионированный наряд.

Наряд содержит восемь обязательных разделов (раздел 7 задания) и не может
расширить allowlist задания: файлы вне разрешённого списка — ошибка плана.
Исполнитель получает только наряд, разрешённые файлы и вывод инструментов.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import AgentConfig, Clock, SystemClock
from .contracts import (
    TaskContract,
    TaskParseError,
    extract_json_block,
    load_schema,
    validate_instance,
)
from .llm import LlmResponse, LlmTransport

PLANNER_PROMPT_VERSION = "planner_v1"
ORDER_SECTIONS = (
    "objective",
    "baseline",
    "allowed_files",
    "forbidden",
    "steps",
    "tests",
    "acceptance",
    "report_format",
)
DEFAULT_FORBIDDEN = (
    "не менять файлы вне allowlist",
    "не менять тесты, чтобы скрыть дефект",
    "не менять правила проекта, решения и секреты",
    "не выполнять merge, tag и push",
    "остановиться при неожиданном сценарии",
)


class PlanError(RuntimeError):
    """Наряд не соответствует контракту."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Order:
    """Наряд исполнителю."""

    task_id: str
    version: int
    model: str
    created_at: str
    sections: dict[str, Any] = field(default_factory=dict)
    read_files: tuple[str, ...] = ()
    revision_reason: str = ""

    @property
    def allowed_files(self) -> tuple[str, ...]:
        return tuple(str(item) for item in self.sections.get("allowed_files") or ())

    @property
    def tests(self) -> tuple[str, ...]:
        return tuple(str(item) for item in self.sections.get("tests") or ())

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "task_id": self.task_id,
            "version": self.version,
            "model": self.model,
            "created_at": self.created_at,
            "read_files": list(self.read_files),
            "sections": self.sections,
        }
        if self.revision_reason:
            payload["revision_reason"] = self.revision_reason
        return payload

    def to_text(self) -> str:
        """Текст наряда для исполнителя: цель, рамки, шаги, тесты, приёмка."""
        sections = self.sections
        lines = [f"НАРЯД {self.task_id} версия {self.version}", ""]
        lines.append(f"1. Цель: {sections.get('objective', '')}")
        lines.append(f"2. Исходное состояние: {sections.get('baseline', '')}")
        lines.append("3. Разрешённые файлы:")
        lines.extend(f"   - {item}" for item in sections.get("allowed_files") or ["(нет)"])
        if self.read_files:
            lines.append("3a. Файлы только для чтения (менять запрещено):")
            lines.extend(f"   - {item}" for item in self.read_files)
        lines.append("4. Запрещённые действия:")
        lines.extend(f"   - {item}" for item in sections.get("forbidden") or DEFAULT_FORBIDDEN)
        lines.append("5. Пошаговый план:")
        lines.extend(
            f"   {index}. {step}" for index, step in enumerate(sections.get("steps") or [], 1)
        )
        lines.append("6. Тесты и команды:")
        lines.extend(f"   - {item}" for item in sections.get("tests") or ["(нет)"])
        lines.append("7. Критерии приёмки:")
        lines.extend(f"   - {item}" for item in sections.get("acceptance") or [])
        lines.append(f"8. Формат отчёта: {sections.get('report_format', '')}")
        if self.revision_reason:
            lines.extend(["", f"Причина новой версии: {self.revision_reason}"])
        return "\n".join(lines)

    def check_allowed_files(self, contract: TaskContract) -> None:
        """Наряд не расширяет allowlist задания."""
        outside = [path for path in self.allowed_files if path not in contract.files_allowlist]
        if outside:
            raise PlanError(
                "plan_outside_allowlist",
                "Наряд расширяет allowlist задания: " + ", ".join(sorted(outside)),
            )


def direct_order(contract: TaskContract, model: str, *, clock: Clock | None = None) -> Order:
    """Наряд для простого маршрута: строится из задания без вызова модели.

    Простая задача идёт к исполнителю напрямую (раздел 6 задания); рамки берутся
    из контракта, поэтому allowlist и запреты совпадают с проверенным заданием.
    """
    moment = (clock or SystemClock()).now()
    sections: dict[str, Any] = {
        "objective": contract.objective,
        "baseline": "простой маршрут: состояние указано в задании, наряд не выпускался",
        "allowed_files": list(contract.files_allowlist),
        "forbidden": list(DEFAULT_FORBIDDEN),
        "steps": [f"Выполнить цель задания: {contract.objective}"],
        "tests": list(contract.test_commands or contract.commands_allowlist),
        "acceptance": list(contract.acceptance),
        "report_format": "краткий отчёт: что сделано, тесты, замечания",
    }
    return Order(
        task_id=contract.task_id,
        version=1,
        model=model,
        created_at=moment.isoformat(),
        sections=sections,
        read_files=tuple(contract.read_files),
    )


def write_order(path_dir: Path, order: Order) -> Path:
    """Сохраняет наряд в каталог прогона как `order_vN.json`."""
    directory = Path(path_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"order_v{order.version}.json"
    path.write_text(
        json.dumps(order.as_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


class Planner:
    """Планировщик: один вызов сильной модели на наряд."""

    def __init__(
        self,
        transport: LlmTransport,
        config: AgentConfig,
        adapter: Any,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._transport = transport
        self._config = config
        self._adapter = adapter
        self._clock = clock or SystemClock()

    def build_prompt(
        self,
        contract: TaskContract,
        file_context: dict[str, str],
        *,
        readonly_context: dict[str, str] | None = None,
        version: int = 1,
        previous: Order | None = None,
        return_report: dict[str, Any] | None = None,
    ) -> str:
        adapter_info = self._adapter.describe() if hasattr(self._adapter, "describe") else {}
        lines = [
            "Ты — планировщик внутреннего конвейера. Составь наряд исполнителю.",
            "Ответ — только JSON без пояснений.",
            "",
            "ЗАДАНИЕ:",
            f"task_id: {contract.task_id}",
            f"task_type: {contract.task_type}, priority: {contract.priority}",
            f"objective: {contract.objective}",
            f"версия наряда: {version}",
            "",
            "РАЗРЕШЁННЫЕ ФАЙЛЫ (расширять нельзя):",
            *[f"- {path}" for path in contract.files_allowlist],
            "",
            "ФАЙЛЫ ТОЛЬКО ДЛЯ ЧТЕНИЯ (контекст, менять нельзя):",
            *([f"- {path}" for path in contract.read_files] or ["- (нет)"]),
            "",
            "РАЗРЕШЁННЫЕ КОМАНДЫ:",
            *[f"- {command}" for command in contract.commands_allowlist],
            "",
            "КРИТЕРИИ ПРИЁМКИ ЗАДАНИЯ:",
            *[f"- {item}" for item in contract.acceptance],
            "",
            "ЗАПРЕЩЁННЫЕ ПУТИ ПРОЕКТА:",
            *[f"- {path}" for path in adapter_info.get("protected", [])],
            "",
            "ИСХОДНОЕ СОСТОЯНИЕ ФАЙЛОВ:",
        ]
        for path, text in file_context.items():
            lines.extend([f"--- {path} ---", text, "--- конец файла ---"])
        for path, text in (readonly_context or {}).items():
            lines.extend(
                [f"--- {path} (только для чтения) ---", text, "--- конец файла ---"]
            )
        if contract.body:
            lines.extend(["", "ТЕЛО ЗАДАНИЯ:", contract.body])
        if previous is not None:
            lines.extend(["", "ПРЕДЫДУЩИЙ НАРЯД:", previous.to_text()])
        if return_report:
            lines.extend(
                [
                    "",
                    "ВОЗВРАТ ИСПОЛНИТЕЛЯ:",
                    json.dumps(return_report, ensure_ascii=False, indent=2),
                    "Выпусти новую версию наряда с учётом возврата.",
                ]
            )
        lines.extend(
            [
                "",
                "ТРЕБОВАНИЯ К ОТВЕТУ:",
                '{"task_id": "...", "version": N, "sections": {',
                '  "objective": "...", "baseline": "...", "allowed_files": [...],',
                '  "forbidden": [...], "steps": [...], "tests": [...],',
                '  "acceptance": [...], "report_format": "..."}}',
                "Правила: allowed_files — только из разрешённого списка;",
                "шаги небольшие и проверяемые; тесты не переписываются под реализацию;",
                "если требований не хватает — укажи это в objective и останови работу.",
            ]
        )
        return "\n".join(lines)

    def plan(
        self,
        contract: TaskContract,
        *,
        file_context: dict[str, str],
        readonly_context: dict[str, str] | None = None,
        version: int = 1,
        previous: Order | None = None,
        return_report: dict[str, Any] | None = None,
    ) -> tuple[Order, LlmResponse]:
        prompt = self.build_prompt(
            contract,
            file_context,
            readonly_context=readonly_context,
            version=version,
            previous=previous,
            return_report=return_report,
        )
        response = self._transport.complete(
            model=self._config.models.strong, prompt=prompt, purpose="planner"
        )
        order = self.parse(response.text, contract, version=version, model=response.model)
        if previous is not None:
            reason = str((return_report or {}).get("unexpected_case", "")).strip()
            order.revision_reason = reason or "новая версия наряда"
        return order, response

    def parse(self, text: str, contract: TaskContract, *, version: int, model: str) -> Order:
        """Разбирает и проверяет наряд: восемь разделов, рамки, схема."""
        try:
            payload = extract_json_block(text)
        except TaskParseError as exc:
            raise PlanError("bad_plan", str(exc)) from exc
        if not isinstance(payload, dict):
            raise PlanError("bad_plan", "Наряд должен быть JSON-объектом")
        sections = payload.get("sections")
        if not isinstance(sections, dict):
            raise PlanError("bad_plan", "В наряде нет раздела sections")
        missing = [
            name
            for name in ORDER_SECTIONS
            if name not in sections or sections[name] in ("", [], None)
        ]
        if missing:
            raise PlanError(
                "bad_plan", "В наряде нет обязательных разделов: " + ", ".join(missing)
            )
        order = Order(
            task_id=contract.task_id,
            version=int(payload.get("version") or version),
            model=str(model or payload.get("model") or ""),
            created_at=str(payload.get("created_at") or self._clock.now().isoformat()),
            sections={name: sections[name] for name in ORDER_SECTIONS},
            read_files=tuple(contract.read_files),
        )
        issues = validate_instance(order.as_dict(), load_schema("plan"))
        if issues:
            raise PlanError("plan_schema", "; ".join(issue.message for issue in issues[:3]))
        order.check_allowed_files(contract)
        return order

        lines.append(f"8. Формат отчёта: {sections.get('report_format', '')}")
        if self.revision_reason:
            lines.extend(["", f"Причина новой версии: {self.revision_reason}"])
        return "\n".join(lines)

    def check_allowed_files(self, contract: TaskContract) -> None:
        outside = [path for path in self.allowed_files if path not in contract.files_allowlist]
        if outside:
            raise PlanError(
                "plan_outside_allowlist",
                "Наряд расширяет allowlist задания: " + ", ".join(sorted(outside)),
            )
