"""Проверка восстановления резервной копии вне приложения (FR-12).

Использование:
    python -m app.tools.restore_check --archive путь\\к\\mes-daily-....mesbk --dest C:\\MES_restore
"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import sys
import zipfile
from pathlib import Path

from ..config import load_settings
from ..infra.secrets import SecretStore, get_backup_passphrase
from ..services.backup import decrypt_payload


def restore_and_check(archive: Path, dest: Path) -> dict[str, object]:
    settings = load_settings()
    passphrase = get_backup_passphrase(SecretStore(settings.secrets_path))
    payload = decrypt_payload(archive.read_bytes(), passphrase)
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
        bundle.extractall(dest)
    restored_db = dest / "db" / settings.db_filename
    if not restored_db.exists():
        raise FileNotFoundError("В архиве отсутствует база данных")
    connection = sqlite3.connect(str(restored_db))
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        counts = {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("owner", "business", "study_group", "inquiry", "consent")
        }
    finally:
        connection.close()
    return {"integrity": integrity, "counts": counts, "restored_db": str(restored_db)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка восстановления копии MES")
    parser.add_argument("--archive", required=True, help="Путь к файлу .mesbk")
    parser.add_argument("--dest", required=True, help="Каталог для восстановления")
    args = parser.parse_args(argv)
    result = restore_and_check(Path(args.archive), Path(args.dest))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["integrity"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
