"""Контроль объёма хранилища (FR-09, MES-D028, NFR-10)."""

from __future__ import annotations

from pathlib import Path

from ..config import Settings


def dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def storage_status(settings: Settings) -> dict[str, object]:
    db_bytes = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(settings.db_path) + suffix)
        if candidate.exists():
            db_bytes += candidate.stat().st_size
    files_bytes = dir_size(settings.files_dir)
    logs_bytes = dir_size(settings.logs_dir)
    total = db_bytes + files_bytes + logs_bytes
    limit = settings.storage_limit_mb * 1024 * 1024
    percent = round(100 * total / limit, 1) if limit else 0.0
    return {
        "db_mb": round(db_bytes / 1024 / 1024, 2),
        "files_mb": round(files_bytes / 1024 / 1024, 2),
        "logs_mb": round(logs_bytes / 1024 / 1024, 2),
        "total_mb": round(total / 1024 / 1024, 2),
        "limit_mb": settings.storage_limit_mb,
        "percent": percent,
        "warning": percent >= 80,
    }
