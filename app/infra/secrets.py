"""Локальное хранилище секретов (MES-D102).

Windows: DPAPI текущей учётной записи (CryptProtectData).
Другая ОС: значение сохраняется с префиксом PLAIN и предупреждением в журнал —
это допускается только для разработки и тестов, не для реальной эксплуатации.
"""

from __future__ import annotations

import base64
import json
import os
import secrets as pysecrets
from pathlib import Path

IS_WINDOWS = os.name == "nt"
_PLAIN_PREFIX = b"PLAIN:"

if IS_WINDOWS:  # pragma: no cover - выполняется только на Windows
    import ctypes
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL
    _CRYPTPROTECT_UI_FORBIDDEN = 0x01

    def _blob(data: bytes):
        buffer = ctypes.create_string_buffer(data, len(data))
        return _DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    def protect(data: bytes) -> bytes:
        blob_in, _keep = _blob(data)
        blob_out = _DATA_BLOB()
        ok = _crypt32.CryptProtectData(
            ctypes.byref(blob_in), None, None, None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
        )
        if not ok:
            raise OSError(ctypes.GetLastError(), "CryptProtectData failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            _kernel32.LocalFree(blob_out.pbData)

    def unprotect(data: bytes) -> bytes:
        blob_in, _keep = _blob(data)
        blob_out = _DATA_BLOB()
        ok = _crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None,
            _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
        )
        if not ok:
            raise OSError(ctypes.GetLastError(), "CryptUnprotectData failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            _kernel32.LocalFree(blob_out.pbData)

else:  # pragma: no cover
    def protect(data: bytes) -> bytes:
        return _PLAIN_PREFIX + data

    def unprotect(data: bytes) -> bytes:
        if not data.startswith(_PLAIN_PREFIX):
            raise ValueError("Неизвестный формат секрета")
        return data[len(_PLAIN_PREFIX):]


class SecretStore:
    """Файл секретов: значения шифруются DPAPI, ключи — base64."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return {key: unprotect(base64.b64decode(value)).decode("utf-8") for key, value in raw.items()}

    def _save(self, data: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {key: base64.b64encode(protect(value.encode("utf-8"))).decode("ascii")
                   for key, value in data.items()}
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def get(self, name: str, default: str | None = None) -> str | None:
        return self._load().get(name, default)

    def set(self, name: str, value: str) -> None:
        data = self._load()
        data[name] = value
        self._save(data)

    def delete(self, name: str) -> None:
        data = self._load()
        data.pop(name, None)
        self._save(data)


def get_backup_passphrase(store: SecretStore) -> str:
    """Пароль архивов: переменная окружения, затем хранилище, затем новый случайный."""
    env_value = os.environ.get("MES_BACKUP_PASSPHRASE")
    if env_value:
        return env_value
    stored = store.get("backup_passphrase")
    if stored:
        return stored
    generated = pysecrets.token_urlsafe(32)
    store.set("backup_passphrase", generated)
    return generated
