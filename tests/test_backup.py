"""T-FR12: резервное копирование при изменениях, шифрование и проверка восстановления."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from app.adapters.archive import encrypt as encrypt_payload
from app.infra.migrate import MigrationError
from app.infra.secrets import SecretStore, get_backup_passphrase
from app.services.backup import (
    BackupError,
    cleanup_verify_temp,
    create_backup,
    decrypt_payload,
    fingerprint,
    pre_migration_backup,
    verify_archive,
)
from app.services.business import create_business, create_owner


def _seed(conn, clock) -> int:
    owner_id = create_owner(conn, "Владелец", None, clock.now_iso())
    return create_business(conn, owner_id, "БАБА-КЛАВА", "Севастополь", clock.now_iso())


def test_backup_skipped_when_external_disk_missing(conn, settings, journal, clock):
    _seed(conn, clock)
    result = create_backup(conn, settings, journal, clock)
    assert result["kind"] == "skipped_no_disk"
    row = conn.execute("SELECT kind FROM backup_log ORDER BY id DESC LIMIT 1").fetchone()
    assert row["kind"] == "skipped_no_disk"


def test_backup_created_only_when_data_changes(conn, settings_with_disk, journal, clock):
    _seed(conn, clock)
    first = create_backup(conn, settings_with_disk, journal, clock)
    assert first["kind"] == "daily"
    assert Path(str(first["path"])).exists()
    assert int(str(first["size"])) > 0

    second = create_backup(conn, settings_with_disk, journal, clock)
    assert second["kind"] == "skipped_no_changes"

    create_owner(conn, "Второй владелец", None, clock.now_iso())
    third = create_backup(conn, settings_with_disk, journal, clock)
    assert third["kind"] == "daily"
    assert third["path"] != first["path"]


def test_backup_archive_encrypted_and_verifiable(conn, settings_with_disk, journal, clock, tmp_path):
    _seed(conn, clock)
    created = create_backup(conn, settings_with_disk, journal, clock)
    archive = Path(str(created["path"]))
    assert archive.read_bytes().startswith(b"MESBK1")

    with pytest.raises(BackupError):
        decrypt_payload(archive.read_bytes(), "wrong-passphrase")

    result = verify_archive(conn, settings_with_disk, journal, clock, archive, tmp_path / "restore")
    assert result["result"] == "ok"
    assert result["counts"]["business"] == 1
    row = conn.execute("SELECT verify_result FROM backup_log WHERE archive_path = ?", (str(archive),)).fetchone()
    assert row["verify_result"] is not None


def test_fingerprint_changes_with_occupancy(conn, settings, clock):
    business_id = _seed(conn, clock)
    conn.execute(
        "INSERT INTO direction (business_id, name) VALUES (?, 'Подготовка к школе')", (business_id,)
    )
    direction_id = conn.execute("SELECT id FROM direction").fetchone()["id"]
    before = fingerprint(conn, settings.files_dir)
    conn.execute(
        "INSERT INTO study_group (business_id, direction_id, weekdays, start_time, capacity, enrolled,"
        " free_seats, data_state, status, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (business_id, direction_id, "1,3", "18:50", 6, 4, 2, "actual", "active", clock.now_iso()),
    )
    after = fingerprint(conn, settings.files_dir)
    assert before != after


def test_pre_migration_backup_created_for_existing_base(conn, settings_with_disk, clock):
    before = {row["id"] for row in conn.execute("SELECT id FROM backup_log")}
    pre_migration_backup(conn, settings_with_disk, clock, 1, [2])
    created = [dict(row) for row in conn.execute("SELECT * FROM backup_log ORDER BY id")]
    new_rows = [row for row in created if row["id"] not in before]
    assert len(new_rows) == 1
    assert new_rows[0]["kind"] == "manual"
    archive = Path(str(new_rows[0]["archive_path"]))
    assert archive.exists()
    assert archive.read_bytes().startswith(b"MESBK1")
    logged = conn.execute(
        "SELECT count(*) FROM tech_log WHERE code = 'schema.backup_before_migration'"
    ).fetchone()[0]
    assert logged == 1


def test_pre_migration_backup_required_when_disk_missing(conn, settings, clock):
    with pytest.raises(MigrationError):
        pre_migration_backup(conn, settings, clock, 1, [2])
    row = conn.execute("SELECT kind FROM backup_log ORDER BY id DESC LIMIT 1").fetchone()
    assert row["kind"] == "skipped_no_disk"


def test_pre_migration_backup_skipped_for_new_base(conn, settings, clock):
    pre_migration_backup(conn, settings, clock, 0, [1, 2])
    assert conn.execute("SELECT count(*) FROM backup_log").fetchone()[0] == 0


def test_verify_archive_removes_temp_directory(conn, settings_with_disk, journal, clock):
    """MES-D142: каталог распаковки удаляется сразу после успешной проверки."""
    _seed(conn, clock)
    created = create_backup(conn, settings_with_disk, journal, clock)
    dest = settings_with_disk.data_dir / "verify" / "20261122-090000"
    result = verify_archive(
        conn, settings_with_disk, journal, clock, Path(str(created["path"])), dest
    )
    assert result["result"] == "ok"
    assert result["temp_removed"] is True
    assert not dest.exists()
    assert not (settings_with_disk.data_dir / "verify").exists()


def test_verify_archive_removes_temp_directory_on_error(conn, settings_with_disk, journal, clock):
    """MES-D142: каталог удаляется и при ошибке проверки."""
    passphrase = get_backup_passphrase(SecretStore(settings_with_disk.secrets_path))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("manifest.json", "{}")
    broken = settings_with_disk.backup_dir / "mes-manual-broken.mesbk"
    broken.write_bytes(encrypt_payload(buffer.getvalue(), passphrase))
    dest = settings_with_disk.data_dir / "verify" / "20261122-090001"
    with pytest.raises(BackupError):
        verify_archive(conn, settings_with_disk, journal, clock, broken, dest)
    assert not dest.exists()


def test_verify_archive_does_not_delete_foreign_directory(conn, settings_with_disk, journal, clock):
    """Удаляется только каталог внутри data/verify, чужие пути не затрагиваются."""
    _seed(conn, clock)
    created = create_backup(conn, settings_with_disk, journal, clock)
    dest = settings_with_disk.data_dir / "restore-temp"
    result = verify_archive(
        conn, settings_with_disk, journal, clock, Path(str(created["path"])), dest
    )
    assert result["result"] == "ok"
    assert result["temp_removed"] is False
    assert dest.exists()


def test_cleanup_verify_temp_removes_leftovers(conn, settings_with_disk, journal):
    """MES-D142: остатки прерванной проверки удаляются при следующем запуске."""
    leftover = settings_with_disk.data_dir / "verify" / "20261122-090000" / "db"
    leftover.mkdir(parents=True)
    (leftover / "mes.sqlite3").write_bytes(b"x")
    removed = cleanup_verify_temp(settings_with_disk, journal)
    assert removed == 1
    assert not (settings_with_disk.data_dir / "verify" / "20261122-090000").exists()
    assert not (settings_with_disk.data_dir / "verify").exists()
    logged = conn.execute(
        "SELECT count(*) FROM tech_log WHERE code = 'backup.verify_cleanup'"
    ).fetchone()[0]
    assert logged == 1
