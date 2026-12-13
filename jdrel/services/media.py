"""Gravações do atendimento (tela e áudio completo) no disco."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jdrel.config import STORAGE_DIR
from jdrel.utils import safe_json

# Gravação completa de cada fonte de áudio (prévia), além da tela.
MEDIA_KINDS = {
    "screen_recording": "video/webm",
    "audio_cliente": "audio/webm",
    "audio_tecnico": "audio/webm",
}

AUDIO_MEDIA_KINDS = ("audio_cliente", "audio_tecnico")


def media_file(attendance_id: str, kind: str) -> Path | None:
    """Arquivo salvo de um tipo de mídia (ignora .part e .peaks.json)."""
    folder = STORAGE_DIR / attendance_id

    if not folder.is_dir():
        return None

    for candidate in sorted(folder.glob(f"{kind}.*")):
        if candidate.suffix not in {".part", ".json"}:
            return candidate

    return None


def media_summary(attendance_id: str) -> dict[str, Any]:
    """Informações das gravações salvas (áudio e tela), para a prévia no navegador."""
    summary: dict[str, Any] = {}

    screen = media_file(attendance_id, "screen_recording")

    if screen:
        meta_path = screen.with_name("screen_recording.meta.json")
        meta = safe_json(
            meta_path.read_text(encoding="utf-8") if meta_path.exists() else "",
            {},
        )

        summary["screen"] = {
            "url": f"/api/attendances/{attendance_id}/media/screen_recording",
            "bytes": screen.stat().st_size,
            "duration": meta.get("duration") if isinstance(meta, dict) else None,
        }

    for kind in AUDIO_MEDIA_KINDS:
        path = media_file(attendance_id, kind)

        if not path:
            continue

        peaks_path = path.with_name(f"{kind}.peaks.json")
        meta = safe_json(
            peaks_path.read_text(encoding="utf-8")
            if peaks_path.exists()
            else "",
            {},
        )

        summary[kind.removeprefix("audio_")] = {
            "url": f"/api/attendances/{attendance_id}/media/{kind}",
            "bytes": path.stat().st_size,
            "peaks": meta.get("peaks", []) if isinstance(meta, dict) else [],
            "duration": meta.get("duration") if isinstance(meta, dict) else None,
        }

    return summary
