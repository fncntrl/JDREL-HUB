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

# Iterações do PBKDF2-SHA256 (recomendação atual da OWASP). Os hashes
# antigos, de 310 mil, continuam valendo e são refeitos no próximo login.
PBKDF2_ITERATIONS = 600_000

LEGACY_PBKDF2_ITERATIONS = 310_000


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)

    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
    )

    return (
        f"pbkdf2_sha256${PBKDF2_ITERATIONS}$"
        f"{base64.b64encode(salt).decode()}$"
        f"{base64.b64encode(digest).decode()}"
    )


def _parse_hash(stored: str) -> tuple[int, bytes, bytes] | None:
    """(iterações, salt, digest). Formato antigo: sem o número de iterações."""
    parts = (stored or "").split("$")

    if not parts or parts[0] != "pbkdf2_sha256":
        return None

    if len(parts) == 3:
        iterations, salt_b64, digest_b64 = LEGACY_PBKDF2_ITERATIONS, parts[1], parts[2]
    elif len(parts) == 4 and parts[1].isdigit():
        iterations, salt_b64, digest_b64 = int(parts[1]), parts[2], parts[3]
    else:
        return None

    # Só os valores que o próprio sistema gera (um hash adulterado com
    # bilhões de iterações travaria o servidor).
    if iterations not in (LEGACY_PBKDF2_ITERATIONS, PBKDF2_ITERATIONS):
        return None

    return iterations, base64.b64decode(salt_b64), base64.b64decode(digest_b64)


def verify_password(password: str, stored: str) -> bool:
    try:
        parsed = _parse_hash(stored)

        if not parsed:
            return False

        iterations, salt, expected = parsed

        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            iterations,
        )

        # Hash antigo (menos iterações): completa o custo até o atual, para o
        # tempo do login não revelar se a conta existe (a conta inexistente é
        # conferida contra um hash fictício com as iterações atuais).
        if iterations < PBKDF2_ITERATIONS:
            hashlib.pbkdf2_hmac("sha256", b"equaliza-tempo", salt, PBKDF2_ITERATIONS - iterations)

        return hmac.compare_digest(actual, expected)

    except Exception:
        return False


def password_needs_rehash(stored: str) -> bool:
    """Hash feito com menos iterações que o atual (refazer após o login)."""
    try:
        parsed = _parse_hash(stored)
    except Exception:
        return False

    return bool(parsed) and parsed[0] != PBKDF2_ITERATIONS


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
