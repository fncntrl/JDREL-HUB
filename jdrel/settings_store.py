"""Configurações salvas no banco (chaves de API, modelos etc.), com cache."""

from __future__ import annotations

import os
import threading

from cryptography.fernet import InvalidToken

from jdrel.database import db
from jdrel.security import get_fernet

# Configurações secretas: gravadas criptografadas e nunca devolvidas ao navegador.
SECRET_SUFFIXES = ("_API_KEY", "_SECRET", "_PASSWORD")


def is_secret_setting(key: str) -> bool:
    return key.endswith(SECRET_SUFFIXES)


# Cache em memória das configurações já descriptografadas.
# É invalidado em setting_set; evita consulta + descriptografia a cada requisição.
_settings_cache: dict[str, str] | None = None

_settings_lock = threading.Lock()


def _load_settings() -> dict[str, str]:
    global _settings_cache

    with _settings_lock:
        if _settings_cache is None:
            with db() as conn:
                rows = conn.execute(
                    "SELECT key, value FROM settings"
                ).fetchall()

            loaded: dict[str, str] = {}

            for row in rows:
                value = row["value"]

                if is_secret_setting(row["key"]) and value:
                    try:
                        value = get_fernet().decrypt(value.encode()).decode()
                    except (InvalidToken, ValueError):
                        value = ""

                loaded[row["key"]] = value

            _settings_cache = loaded

        return _settings_cache


def setting_get(key: str, default: str = "") -> str:
    value = _load_settings().get(key)
    return default if value is None else value


def setting_set(key: str, value: str) -> None:
    global _settings_cache

    if is_secret_setting(key) and value:
        value = get_fernet().encrypt(value.encode()).decode()

    with db() as conn:
        conn.execute(
            """
            INSERT INTO settings(key, value)
            VALUES(?, ?)
            ON CONFLICT(key)
            DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )

    with _settings_lock:
        _settings_cache = None


def effective_setting(
    key: str,
    env_name: str,
    default: str = "",
) -> str:
    """Valor salvo no painel primeiro; depois o .env; por último o padrão.

    O .env serve de valor inicial: o que o administrador escolhe no painel
    (ex.: o modelo do Gemini) precisa valer mesmo com a variável definida."""
    return setting_get(key, "") or os.getenv(env_name) or default


def setting_source(key: str, env_name: str) -> str:
    """De onde vem o valor: 'painel', 'env' ou '' (não configurado)."""
    if setting_get(key, ""):
        return "painel"
    return "env" if os.getenv(env_name) else ""
