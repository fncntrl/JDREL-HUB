"""Senhas (PBKDF2) e criptografia das configurações salvas (Fernet)."""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import os
import secrets

from cryptography.fernet import Fernet

from jdrel.config import DATA_DIR

def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)

    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        310_000,
    )

    return (
        f"pbkdf2_sha256$"
        f"{base64.b64encode(salt).decode()}$"
        f"{base64.b64encode(digest).decode()}"
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$", 2)

        if scheme != "pbkdf2_sha256":
            return False

        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)

        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            310_000,
        )

        return hmac.compare_digest(actual, expected)

    except Exception:
        return False


@functools.lru_cache(maxsize=1)
def get_fernet() -> Fernet:
    key_env = os.getenv("SETTINGS_ENCRYPTION_KEY")

    if key_env:
        try:
            return Fernet(key_env.encode())
        except Exception as exc:
            raise RuntimeError(
                "SETTINGS_ENCRYPTION_KEY inválida. "
                "Gere uma chave Fernet válida."
            ) from exc

    key_path = DATA_DIR / ".settings.key"

    if not key_path.exists():
        key_path.write_bytes(Fernet.generate_key())

        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass

    return Fernet(key_path.read_bytes().strip())
