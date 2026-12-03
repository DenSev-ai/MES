"""Ротация файлового технического журнала (ARCHITECTURE §13, MES-D241).

Правила:
- активный файл `mes.log` ротируется при достижении 5 МБ;
- ротированный файл получает имя с датой и временем (`mes-YYYYMMDD-HHMMSS.log`)
  и не маскируется санитизацией, потому что она применяется только к тексту;
- файлы журнала хранятся 30 дней, затем удаляются;
- затрагиваются только файлы `mes*.log` внутри `data/logs`: активный журнал
  не удаляется, другие файлы и каталоги не изменяются.
"""

from __future__ import annotations

from pathlib import Path

from .clock import Clock

MAX_LOG_BYTES = 5 * 1024 * 1024
KEEP_LOG_DAYS = 30
ACTIVE_NAME = "mes.log"


def _rotated_files(logs_dir: Path) -> list[Path]:
    return sorted(
        (path for path in logs_dir.glob("mes-*.log") if path.is_file()),
        key=lambda path: path.stat().st_mtime,
    )


def purge_old_logs(logs_dir: Path, clock: Clock, *, keep_days: int = KEEP_LOG_DAYS) -> list[str]:
    """Удаляет ротированные журналы старше срока хранения."""
    if not logs_dir.is_dir():
        return []
    cutoff = clock.now_utc().timestamp() - keep_days * 86400
    removed: list[str] = []
    for path in _rotated_files(logs_dir):
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            path.unlink(missing_ok=True)
        except OSError:
            continue
        removed.append(path.name)
    return removed


def rotate_if_needed(
    logs_dir: Path,
    clock: Clock,
    *,
    max_bytes: int = MAX_LOG_BYTES,
    keep_days: int = KEEP_LOG_DAYS,
) -> str | None:
    """Ротирует активный журнал, если он достиг предела. Возвращает новое имя."""
    active = logs_dir / ACTIVE_NAME
    try:
        if not active.is_file() or active.stat().st_size < max_bytes:
            return None
    except OSError:
        return None
    stamp = clock.now_msk().strftime("%Y%m%d-%H%M%S")
    candidate = logs_dir / f"mes-{stamp}.log"
    index = 1
    while candidate.exists() and index < 1000:
        candidate = logs_dir / f"mes-{stamp}-{index}.log"
        index += 1
    try:
        active.rename(candidate)
    except OSError:
        return None
    purge_old_logs(logs_dir, clock, keep_days=keep_days)
    return candidate.name
