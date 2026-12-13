"""Funções auxiliares: JSON seguro, extensão de arquivo e pasta do atendimento."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jdrel.config import STORAGE_DIR

def attendance_dir(attendance_id: str) -> Path:
    path = STORAGE_DIR / attendance_id
    path.mkdir(parents=True, exist_ok=True)
    return path


# Únicos formatos aceitos nas gravações, com o tipo em que são servidos.
# Lista fixa: uma extensão livre (.html, .svg) faria o site servir uma
# página do atacante no próprio domínio (XSS).
MEDIA_SUFFIXES = {
    ".webm": "video/webm",
    ".weba": "audio/webm",
    ".mp4": "video/mp4",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
}

_SUFFIX_BY_TYPE = {
    "video/webm": ".webm",
    "audio/webm": ".webm",
    "video/mp4": ".mp4",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mpeg": ".mp3",
}


def media_suffix(filename: str, content_type: str) -> str | None:
    """Extensão segura para uma gravação enviada, ou None se não for áudio
    ou vídeo aceito. Sem extensão no nome, usa o tipo informado."""
    suffix = Path(filename or "").suffix.lower()

    if suffix:
        return suffix if suffix in MEDIA_SUFFIXES else None

    base_type = (content_type or "").split(";")[0].strip().lower()
    return _SUFFIX_BY_TYPE.get(base_type)


def safe_json(text_value: str, fallback: Any) -> Any:
    try:
        return json.loads(text_value)
    except (TypeError, json.JSONDecodeError):
        return fallback
