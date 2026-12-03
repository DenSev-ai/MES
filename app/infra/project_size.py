"""Измерение размера каталога проекта (FR-10, MES-D055, MES-D241).

Правила:
- сканируется только корневой каталог MES; symlink и junction за пределы
  проекта не раскрываются;
- размеры берутся из метаданных файлов, содержимое не читается;
- категории считаются по одному разу, поэтому сумма категорий равна общему
  размеру (без двойного сложения);
- недоступный файл или каталог даёт частичный результат с причиной,
  неполный размер не выдаётся за полный.

Функция вызывается только при формировании технического отчёта: постоянного
фонового сканера нет.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..config import Settings

CATEGORIES: tuple[str, ...] = ("db", "logs", "runtime", "code", "other")

# Каталоги верхнего уровня, которые считаются кодом и документацией проекта.
CODE_DIRS = frozenset({"app", "tests", "docs", "_tools"})
LOG_DIR_NAME = "logs"


def _is_link(entry: os.DirEntry[str]) -> bool:
    """Symlink, junction и прочие точки повторной обработки не раскрываются."""
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return True
    checker = getattr(entry, "is_junction", None)
    if checker is not None:
        try:
            if checker():
                return True
        except OSError:
            return True
    if entry.is_dir(follow_symlinks=False):
        try:
            return bool(entry.stat(follow_symlinks=False).st_file_attributes & 0x400)
        except (AttributeError, OSError):
            return False
    return False


def _category(relative: tuple[str, ...], settings: Settings) -> str:
    if not relative:
        return "other"
    name = relative[0]
    if name in CODE_DIRS:
        return "code"
    if name == settings.data_dir.name:
        if len(relative) == 1:
            return "runtime"
        if relative[1] == LOG_DIR_NAME:
            return "logs"
        if relative[1].startswith(settings.db_filename):
            return "db"
        return "runtime"
    return "other"


def measure_project(settings: Settings) -> dict[str, object]:
    """Размер проекта в байтах по категориям, без чтения содержимого файлов."""
    root = Path(settings.base_dir)
    sizes = {name: 0 for name in CATEGORIES}
    total = 0
    unreadable = 0

    def walk(directory: Path, relative: tuple[str, ...]) -> None:
        nonlocal total, unreadable
        try:
            entries = list(os.scandir(directory))
        except OSError:
            unreadable += 1
            return
        for entry in entries:
            if _is_link(entry):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    walk(Path(entry.path), relative + (entry.name,))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                size = entry.stat(follow_symlinks=False).st_size
            except OSError:
                unreadable += 1
                continue
            total += size
            sizes[_category(relative + (entry.name,), settings)] += size

    walk(root, ())
    return {
        "total_bytes": total,
        "categories": sizes,
        "partial": unreadable > 0,
        "unreadable": unreadable,
    }


def megabytes(value: int | None) -> float:
    return round((value or 0) / 1024 / 1024, 2)


def format_report(measurement: dict[str, object], previous_bytes: int | None) -> list[str]:
    """Строки отчёта: размер, изменение и категории без двойного сложения."""
    total = int(measurement.get("total_bytes") or 0)
    categories = measurement.get("categories") or {}
    suffix = ""
    if measurement.get("partial"):
        suffix = f" (частично: недоступных объектов — {measurement.get('unreadable', 0)})"
    lines = [f"Размер каталога проекта: {megabytes(total)} МБ{suffix}"]
    if previous_bytes is None:
        lines.append("Изменение размера: нет предыдущего замера")
    else:
        delta = total - int(previous_bytes)
        sign = "+" if delta >= 0 else "−"
        lines.append(
            f"Изменение размера: {sign}{megabytes(abs(delta))} МБ "
            f"(предыдущий замер {megabytes(int(previous_bytes))} МБ)"
        )
    parts = [
        f"БД {megabytes(int(categories.get('db', 0)))} МБ",
        f"журналы {megabytes(int(categories.get('logs', 0)))} МБ",
        f"runtime-данные {megabytes(int(categories.get('runtime', 0)))} МБ",
        f"код и документы {megabytes(int(categories.get('code', 0)))} МБ",
        f"прочее {megabytes(int(categories.get('other', 0)))} МБ",
    ]
    lines.append("Категории (каждый файл учтён один раз): " + ", ".join(parts))
    return lines
