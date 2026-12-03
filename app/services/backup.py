"""Резервное копирование при изменениях (FR-12, MES-D108).

Правила:
- копия не чаще раза в сутки и только при появлении изменений;
- внешний носитель: если каталог копий недоступен — пропуск с записью;
- архив шифруется AES-256-GCM (`cryptography`, A-06 закрыт), ключ — из DPAPI;
- ротация: 14 ежедневных и одна месячная копия, не старше 30 суток.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from ..adapters.archive import ArchiveError, decrypt as decrypt_payload, encrypt as encrypt_payload
from ..config import Settings
from ..infra.clock import Clock
from ..infra.db import fetch_one, transaction
from ..infra.logging import Journal
from ..infra.migrate import MigrationError
from ..infra.secrets import SecretStore, get_backup_passphrase
from . import alerts
from .business import get_setting, set_setting

KEEP_DAILY = 14
MAX_AGE_DAYS = 30
VERIFY_DIR = "verify"

# Таблицы, изменения которых учитываются при принятии решения о копии.
TRACKED_TABLES: tuple[tuple[str, str | None], ...] = (
    ("owner", "created_at"),
    ("business", "created_at"),
    ("direction", None),
    ("study_group", "updated_at"),
    ("occupancy_snapshot", "captured_at"),
    ("metric_target", None),
    ("inquiry", "updated_at"),
    ("contact_attempt", "created_at"),
    ("consent_text", "created_at"),
    ("consent", "given_at"),
    ("image_consent", "confirmed_at"),
    ("photo", "created_at"),
    ("material", "updated_at"),
    ("approval_package", "created_at"),
    ("market_observation", "created_at"),
    ("market_report", "generated_at"),
    ("anonymized_aggregate", "created_at"),
    ("stage_log", "demonstrated_at"),
)


# Единый класс ошибок архива и копирования (используется маршрутами и тестами).
BackupError = ArchiveError


def backup_target_available(settings: Settings) -> bool:
    return settings.backup_dir.is_dir()


def _unique_path(candidate: Path) -> Path:
    """Не перезаписывать существующий архив при копировании в ту же секунду."""
    if not candidate.exists():
        return candidate
    for index in range(1, 1000):
        alternative = candidate.with_name(f"{candidate.stem}-{index}{candidate.suffix}")
        if not alternative.exists():
            return alternative
    raise BackupError("Не удалось подобрать имя файла резервной копии")


def fingerprint(conn: sqlite3.Connection, files_dir: Path) -> str:
    """Подпись данных: количества и максимальные метки по таблицам и файлам."""
    parts: list[str] = []
    for table, timestamp_column in TRACKED_TABLES:
        count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        if timestamp_column:
            last = conn.execute(f"SELECT coalesce(max({timestamp_column}), '') FROM {table}").fetchone()[0]
        else:
            last = conn.execute(f"SELECT coalesce(max(rowid), 0) FROM {table}").fetchone()[0]
        parts.append(f"{table}:{count}:{last}")
    files: list[tuple[str, int, int]] = []
    if files_dir.exists():
        for path in sorted(files_dir.rglob("*")):
            if path.is_file():
                stat = path.stat()
                files.append((str(path.relative_to(files_dir)), stat.st_size, int(stat.st_mtime)))
    parts.append(json.dumps(files, ensure_ascii=False))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def rotate(settings: Settings, clock: Clock) -> list[str]:
    """Удаляет лишние и устаревшие копии. Возвращает имена удалённых файлов."""
    if not backup_target_available(settings):
        return []
    files = sorted(settings.backup_dir.glob("mes-*.mesbk"), key=lambda p: p.stat().st_mtime, reverse=True)
    daily = [p for p in files if "-daily-" in p.name]
    monthly = [p for p in files if "-monthly-" in p.name]
    obsolete = set(daily[KEEP_DAILY:]) | set(monthly[1:])
    cutoff = clock.now_utc().timestamp() - MAX_AGE_DAYS * 86400
    obsolete |= {p for p in files if p.stat().st_mtime < cutoff}
    removed: list[str] = []
    for path in obsolete:
        path.unlink(missing_ok=True)
        removed.append(path.name)
    return removed


def _log_backup(
    conn: sqlite3.Connection,
    started_at: str,
    finished_at: str,
    kind: str,
    changes: int,
    archive_path: str | None = None,
    size: int | None = None,
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO backup_log (started_at, finished_at, kind, changes_detected, archive_path, size_bytes)"
            " VALUES (?,?,?,?,?,?)",
            (started_at, finished_at, kind, changes, archive_path, size),
        )


def build_payload(conn: sqlite3.Connection, settings: Settings, clock: Clock) -> bytes:
    buffer = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp:
        snapshot_path = Path(tmp) / settings.db_filename
        target = sqlite3.connect(str(snapshot_path))
        try:
            conn.backup(target)
        finally:
            target.close()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot_path, arcname=f"db/{settings.db_filename}")
            if settings.files_dir.exists():
                for path in sorted(settings.files_dir.rglob("*")):
                    if path.is_file():
                        archive.write(path, arcname=f"files/{path.relative_to(settings.files_dir).as_posix()}")
            manifest = {
                "created_at": clock.now_iso(),
                "schema_version": conn.execute("PRAGMA user_version").fetchone()[0],
                "app_version": "0.1.0",
                "tables": {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                           for table, _ in TRACKED_TABLES},
            }
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    return buffer.getvalue()


def create_backup(
    conn: sqlite3.Connection,
    settings: Settings,
    journal: Journal,
    clock: Clock,
    kind: str = "daily",
    force: bool = False,
) -> dict[str, object]:
    started = clock.now_iso()
    if not backup_target_available(settings):
        _log_backup(conn, started, clock.now_iso(), "skipped_no_disk", 0)
        journal.tech("warning", "MOD-BACKUP", "backup.skipped",
                     "Внешний носитель резервных копий не подключён", {"dir": str(settings.backup_dir)})
        # Пропуск обязательной копии — срочное событие (MES-D241, категория 1).
        alerts.backup_target_unavailable(conn, journal, clock)
        return {"kind": "skipped_no_disk", "path": None}

    current = fingerprint(conn, settings.files_dir)
    if not force and get_setting(conn, "backup.fingerprint") == current:
        _log_backup(conn, started, clock.now_iso(), "skipped_no_changes", 0)
        journal.tech("info", "MOD-BACKUP", "backup.skipped", "Изменений нет, копия не создана")
        return {"kind": "skipped_no_changes", "path": None}

    passphrase = get_backup_passphrase(SecretStore(settings.secrets_path))
    payload = build_payload(conn, settings, clock)
    target_path = _unique_path(settings.backup_dir / f"mes-{kind}-{clock.now_msk():%Y%m%d-%H%M%S}.mesbk")
    try:
        target_path.write_bytes(encrypt_payload(payload, passphrase))
    except OSError as exc:
        _log_backup(conn, started, clock.now_iso(), "error", 1)
        journal.tech("error", "MOD-BACKUP", "backup.write_failed",
                     "Не удалось записать резервную копию", {"error": type(exc).__name__})
        alerts.backup_error(conn, journal, clock, code="BACKUP_WRITE_ERROR")
        no_space = getattr(exc, "errno", None) in (28, 112) or getattr(exc, "winerror", None) == 112
        if no_space:
            alerts.write_failed(conn, journal, clock, code="STORAGE_WRITE_FAILED")
        raise BackupError("Не удалось записать резервную копию") from exc
    size = target_path.stat().st_size
    _log_backup(conn, started, clock.now_iso(), kind, 1, str(target_path), size)
    set_setting(conn, "backup.fingerprint", current, clock.now_iso())
    removed = rotate(settings, clock)
    journal.tech("info", "MOD-BACKUP", "backup.created", "Создана резервная копия",
                 {"path": str(target_path), "size": size, "rotated": len(removed)})
    journal.audit("backup.create", entity="backup", entity_id=target_path.name)
    return {"kind": kind, "path": str(target_path), "size": size, "rotated": removed}


def verify_dir(settings: Settings) -> Path:
    """Каталог временной распаковки при проверке восстановления (MES-D142)."""
    return settings.data_dir / VERIFY_DIR


def _remove_verify_dir(settings: Settings, dest_dir: Path) -> bool:
    """Удаляет временный каталог проверки; вне `data/verify` ничего не трогает."""
    root = verify_dir(settings).resolve()
    target = Path(dest_dir).resolve()
    if target == root or not target.is_relative_to(root):
        return False
    shutil.rmtree(target, ignore_errors=True)
    if target.exists():
        return False
    try:
        root.rmdir()  # пустой data/verify после проверки тоже не нужен
    except OSError:
        pass
    return True


def cleanup_verify_temp(settings: Settings, journal: Journal | None = None) -> int:
    """Удаляет остатки проверок восстановления, прерванных в прошлый раз (MES-D142)."""
    root = verify_dir(settings)
    if not root.is_dir():
        return 0
    removed = 0
    for child in sorted(root.iterdir()):
        try:
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
            removed += 1
        except OSError:
            continue
    if removed and journal is not None:
        journal.tech(
            "info", "MOD-BACKUP", "backup.verify_cleanup",
            "Удалены временные каталоги проверки восстановления", {"removed": removed},
        )
    if removed:
        try:
            root.rmdir()
        except OSError:
            pass
    return removed


def verify_archive(
    conn: sqlite3.Connection,
    settings: Settings,
    journal: Journal,
    clock: Clock,
    archive_path: Path,
    dest_dir: Path,
) -> dict[str, object]:
    """Распаковывает копию, проверяет целостность и удаляет временный каталог (MES-D142).

    Каталог распаковки удаляется и при успешной проверке, и при ошибке;
    остатки после прерванного запуска удаляет `cleanup_verify_temp` при старте.
    """
    passphrase = get_backup_passphrase(SecretStore(settings.secrets_path))
    try:
        payload = decrypt_payload(Path(archive_path).read_bytes(), passphrase)
        dest_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            archive.extractall(dest_dir)
        restored_path = dest_dir / "db" / settings.db_filename
        if not restored_path.exists():
            raise BackupError("В архиве отсутствует база данных")
        restored = sqlite3.connect(str(restored_path))
        try:
            integrity = restored.execute("PRAGMA integrity_check").fetchone()[0]
            counts = {table: restored.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                      for table in ("owner", "business", "study_group", "inquiry", "consent")}
        finally:
            restored.close()
        result = "ok" if integrity == "ok" else f"failed: {integrity}"
    except Exception as exc:
        # Ошибка проверки целостности копии — срочное событие (MES-D241, категория 2).
        alerts.backup_verify_failed(
            conn, journal, clock, code="VERIFY_ERROR", reason=type(exc).__name__
        )
        raise
    finally:
        temp_removed = _remove_verify_dir(settings, dest_dir)
    if result != "ok":
        alerts.backup_verify_failed(conn, journal, clock, code="VERIFY_FAILED", reason=str(result))
    details = json.dumps(
        {"integrity": integrity, "counts": counts, "temp_removed": temp_removed},
        ensure_ascii=False,
    )
    with transaction(conn):
        conn.execute(
            "UPDATE backup_log SET verify_result = ?, verify_at = ?"
            " WHERE id = (SELECT max(id) FROM backup_log WHERE archive_path = ?)",
            (details, clock.now_iso(), str(archive_path)),
        )
    journal.tech("info" if result == "ok" else "error", "MOD-BACKUP", "backup.verified",
                 "Проверка восстановления выполнена", {"result": result, "counts": counts})
    journal.audit("backup.verify", entity="backup", entity_id=Path(archive_path).name, result=result)
    return {"integrity": integrity, "counts": counts, "result": result, "temp_removed": temp_removed}


def latest_backup(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return fetch_one(conn, "SELECT * FROM backup_log ORDER BY id DESC LIMIT 1")


def pre_migration_backup(
    conn: sqlite3.Connection,
    settings: Settings,
    clock: Clock,
    current_version: int,
    pending_versions: list[int],
) -> None:
    """Копия существующей базы перед миграцией (ARCHITECTURE.md, 10.4).

    Для новой (пустой) базы копия не требуется. Если копию создать нельзя,
    миграция не выполняется: приложение останавливается с понятной причиной,
    а схема остаётся прежней.

    Копия записывается в `backup_log` с видом `manual`: схема версии 1
    допускает только согласованный перечень видов, а намерение фиксируется
    отдельной записью техжурнала `schema.backup_before_migration`.
    """
    if current_version < 1 or not pending_versions:
        return
    journal = Journal(conn, settings.logs_dir, clock)
    try:
        result = create_backup(conn, settings, journal, clock, kind="manual", force=True)
    except Exception as exc:  # noqa: BLE001 — любая причина блокирует миграцию
        raise MigrationError(f"Копия перед миграцией не создана: {exc}") from exc
    if result["kind"] != "manual":
        raise MigrationError(
            "Копия перед миграцией не создана: каталог резервных копий недоступен"
            f" ({settings.backup_dir}). Подключите внешний носитель и запустите MES снова."
        )
    journal.tech(
        "info",
        "MOD-SETTINGS",
        "schema.backup_before_migration",
        "Создана копия базы перед миграцией",
        {"from_version": current_version, "to_versions": pending_versions,
         "path": result.get("path")},
    )
