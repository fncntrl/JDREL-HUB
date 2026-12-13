"""Funções auxiliares: JSON seguro, extensão de arquivo e pasta do atendimento."""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path
import re
from typing import Any

from jdrel.config import STORAGE_DIR

def attendance_dir(attendance_id: str) -> Path:
    path = STORAGE_DIR / attendance_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_suffix(filename: str, content_type: str) -> str:
    suffix = Path(filename or "").suffix.lower()

    if re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        return suffix

    guessed = mimetypes.guess_extension(content_type or "")

    return guessed or ".bin"


def safe_json(text_value: str, fallback: Any) -> Any:
    try:
        return json.loads(text_value)
    except (TypeError, json.JSONDecodeError):
        return fallback
