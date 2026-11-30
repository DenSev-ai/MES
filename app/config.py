"""Конфигурация приложения.

Значения по умолчанию соответствуют согласованной архитектуре (MES-D113):
локальный сервер на 127.0.0.1, порт 8765 (A-07), данные в ./data.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def _env_port(default: int) -> int:
    """Порт из MES_PORT; проверка Host использует это же значение."""
    raw = os.environ.get("MES_PORT")
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if 1 <= value <= 65535 else default


PORT = _env_port(DEFAULT_PORT)


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    return Path(raw).expanduser().resolve() if raw else default.resolve()


def _env_str(name: str, default: str) -> str:
    raw = (os.environ.get(name) or "").strip()
    return raw or default


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        return default
    return value if value >= 0 else default


@dataclass(frozen=True)
class Settings:
    """Настройки запуска и путей. Не содержит секретов."""

    base_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)
    host: str = DEFAULT_HOST
    port: int = PORT
    timezone: str = "Europe/Moscow"
    db_filename: str = "mes.sqlite3"
    storage_limit_mb: int = 2048
    log_level: str = "info"
    ai_model: str = _env_str("MES_AI_MODEL", "deepseek/deepseek-v4.1-flash-1017")
    ai_base_url: str = _env_str("MES_AI_BASE_URL", "https://openrouter.ai/api/v1")
    ai_monthly_limit_usd: float = _env_float("MES_AI_MONTHLY_LIMIT_USD", 3.0)

    @property
    def data_dir(self) -> Path:
        return _env_path("MES_DATA_DIR", self.base_dir / "data")

    @property
    def db_path(self) -> Path:
        return self.data_dir / self.db_filename

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def secrets_path(self) -> Path:
        return self.data_dir / "secrets.bin"

    @property
    def migrations_dir(self) -> Path:
        return self.base_dir / "app" / "infra" / "migrations"

    @property
    def templates_dir(self) -> Path:
        return self.base_dir / "app" / "templates"

    @property
    def static_dir(self) -> Path:
        return self.base_dir / "app" / "static"

    @property
    def backup_dir(self) -> Path:
        """Каталог резервных копий (внешний диск, MES-D108).

        MES_BACKUP_DIR задаёт путь; по умолчанию — <base>/backups_local,
        что при работе обязательно должно указывать на внешний носитель.
        """
        return _env_path("MES_BACKUP_DIR", self.base_dir / "backups_local")

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.files_dir, self.logs_dir):
            path.mkdir(parents=True, exist_ok=True)


settings = Settings()


def load_settings() -> Settings:
    """Возвращает настройки и создаёт рабочие каталоги."""
    settings.ensure_dirs()
    return settings
