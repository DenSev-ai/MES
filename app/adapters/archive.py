"""Шифрованные архивы резервных копий (FR-12, MES-D108, A-06).

Контейнер: MAGIC (6 байт) + salt (16) + nonce (12) + AES-256-GCM ciphertext.
Ключ выводится PBKDF2-HMAC-SHA256 (200 000 итераций) из пароля,
который хранится в DPAPI-хранилище и никогда не попадает в архив.
"""

from __future__ import annotations

import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

MAGIC = b"MESBK1"
SALT_LEN = 16
NONCE_LEN = 12
KDF_ITERATIONS = 200_000


class ArchiveError(RuntimeError):
    """Ошибка создания, расшифровки или проверки архива."""


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=KDF_ITERATIONS)
    return kdf.derive(passphrase.encode("utf-8"))


def looks_like_archive(blob: bytes) -> bool:
    return blob.startswith(MAGIC)


def encrypt(payload: bytes, passphrase: str) -> bytes:
    salt = os.urandom(SALT_LEN)
    nonce = os.urandom(NONCE_LEN)
    ciphertext = AESGCM(_derive_key(passphrase, salt)).encrypt(nonce, payload, MAGIC)
    return MAGIC + salt + nonce + ciphertext


def decrypt(blob: bytes, passphrase: str) -> bytes:
    if not looks_like_archive(blob):
        raise ArchiveError("Файл не является архивом MES")
    offset = len(MAGIC)
    salt = blob[offset:offset + SALT_LEN]
    nonce = blob[offset + SALT_LEN:offset + SALT_LEN + NONCE_LEN]
    ciphertext = blob[offset + SALT_LEN + NONCE_LEN:]
    try:
        return AESGCM(_derive_key(passphrase, salt)).decrypt(nonce, ciphertext, MAGIC)
    except Exception as exc:  # cryptography raises InvalidTag
        raise ArchiveError("Не удалось расшифровать архив: неверный ключ или повреждённый файл") from exc
