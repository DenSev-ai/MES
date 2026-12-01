"""Очистка накопленных данных старше 15 дней (раздел 11 задания).

Удаляются журналы запусков, `decision.json`, наряды, возвраты, технические
отчёты и метрики. В журнал очистки пишутся только категория, количество и дата:
содержимое заданий, запросов моделей, ответов и персональные данные туда не
попадают.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

RETENTION_DAYS = 15
CATEGORY_RUN = "run"
CATEGORY_PATTERNS: dict[str, tuple[str, ...]] = {
    "journal": ("journal.jsonl",),
    "decision": ("decision.json",),
    "order": ("order_v*.json",),
    "return": ("returns/return_*.json",),
    "report": ("report.md",),
    "metrics": ("metrics.json",),
}
AGE_RE = re.compile(r"^\s*(\d+)\s*(?:d|д|дн|дней|day|days)?\s*$", re.IGNORECASE)
SKIPPED_DIRECTORIES = ("inbox", "rejected")


def parse_age(value: str) -> int:
    """Разбирает срок вида `15d` (или `15`) в число дней."""
    match = AGE_RE.match(str(value))
    if not match:
        raise ValueError(f"Срок «{value}» не разобран: ожидается вид 15d")
    days = int(match.group(1))
    if days <= 0:
        raise ValueError("Срок должен быть больше нуля дней")
    return days


@dataclass
class CleanupReport:
    """Итог очистки: только категории и количества."""

    cutoff: str
    deleted: dict[str, int] = field(default_factory=dict)
    removed_runs: tuple[str, ...] = ()
    dry_run: bool = False
    log_path: Path | None = None

    @property
    def total(self) -> int:
        return sum(self.deleted.values())

    @property
    def empty(self) -> bool:
        return self.total == 0 and not self.removed_runs

    def to_dict(self) -> dict[str, object]:
        return {
            "cutoff": self.cutoff,
            "deleted": dict(self.deleted),
            "removed_runs": list(self.removed_runs),
            "total": self.total,
            "dry_run": self.dry_run,
            "log": str(self.log_path) if self.log_path else "",
        }

    def summary(self) -> str:
        if self.empty:
            return f"Данных старше {self.cutoff} нет"
        parts = [f"{name}: {count}" for name, count in sorted(self.deleted.items())]
        if self.removed_runs:
            parts.append(f"каталогов прогонов: {len(self.removed_runs)}")
        prefix = "Будет удалено" if self.dry_run else "Удалено"
        return f"{prefix} ({self.cutoff}): " + ", ".join(parts)


def _within(path: Path, cutoff: datetime) -> bool:
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return False
    return modified < cutoff


def _run_directories(runs_dir: Path) -> list[Path]:
    if not runs_dir.is_dir():
        return []
    return sorted(
        path
        for path in runs_dir.iterdir()
        if path.is_dir() and path.name not in SKIPPED_DIRECTORIES
    )


def cleanup(
    runs_dir: Path,
    *,
    older_than_days: int = RETENTION_DAYS,
    now: datetime | None = None,
    dry_run: bool = False,
) -> CleanupReport:
    """Удаляет накопленные данные старше срока; пишет только сводку."""
    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(days=int(older_than_days))
    report = CleanupReport(cutoff=cutoff.isoformat(), dry_run=dry_run)
    directory = Path(runs_dir)
    if not directory.is_dir():
        return report

    removed_runs: list[str] = []
    for run_dir in _run_directories(directory):
        removed_here = False
        for category, patterns in CATEGORY_PATTERNS.items():
            for pattern in patterns:
                for path in sorted(run_dir.glob(pattern)):
                    if not path.is_file() or not _within(path, cutoff):
                        continue
                    report.deleted[category] = report.deleted.get(category, 0) + 1
                    removed_here = True
                    if not dry_run:
                        try:
                            path.unlink()
                        except OSError:
                            pass
        if not dry_run and removed_here:
            remaining = [item for item in run_dir.rglob("*") if item.is_file()]
            if not remaining:
                shutil.rmtree(run_dir, ignore_errors=True)
                removed_runs.append(run_dir.name)
        elif dry_run and removed_here:
            remaining = [
                item
                for item in run_dir.rglob("*")
                if item.is_file() and not _within(item, cutoff)
            ]
            if not remaining:
                removed_runs.append(run_dir.name)

    report.removed_runs = tuple(removed_runs)
    if not report.empty and not dry_run:
        report.log_path = _append_log(directory, report)
    return report


def _append_log(runs_dir: Path, report: CleanupReport) -> Path:
    """Сводка очистки: дата, срок, категории и количества. Без содержимого."""
    path = Path(runs_dir) / "retention.log"
    parts = [f"cutoff={report.cutoff}"]
    parts.extend(f"{name}={count}" for name, count in sorted(report.deleted.items()))
    if report.removed_runs:
        parts.append(f"runs={len(report.removed_runs)}")
    line = f"{datetime.now(timezone.utc).isoformat()} " + " ".join(parts) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
    return path


def categories() -> tuple[str, ...]:
    """Перечень категорий очистки (для документации и тестов)."""
    return tuple(CATEGORY_PATTERNS)
