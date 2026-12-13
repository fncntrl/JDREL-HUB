"""Transcrição: texto da conversa, Gemini Live e transcrição de reserva."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

from jdrel.config import STORAGE_DIR
from jdrel.database import db, insert_segments, write_audit
from jdrel.services.gemini import extract_json, gemini_call
from jdrel.settings_store import effective_setting

def transcript_as_text(
    segments: list[dict[str, Any]],
) -> str:
    lines = []

    for item in segments:
        role = (
            "CLIENTE"
            if item.get("source") == "cliente"
            else "TÉCNICO"
        )

        start = max(
            0,
            float(item.get("start", 0)),
        )

        timestamp = (
            f"[{int(start // 60):02d}:"
            f"{int(start % 60):02d}]"
        )

        text_value = str(
            item.get("text", "")
        ).strip()

        if text_value:
            lines.append(
                f"{timestamp} {role}: {text_value}"
            )

    return "\n".join(lines)


def gemini_live_setup(model: str) -> dict[str, Any]:
    return {
        "model": f"models/{model}",
        "generationConfig": {"responseModalities": ["TEXT"]},
        "inputAudioTranscription": {"languageCodes": ["pt-BR"]},
    }


def _utc_iso(delta_seconds: int) -> str:
    moment = datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)
    return moment.isoformat().replace("+00:00", "Z")


# Limites por requisição: vários trechos juntos (poucas chamadas por
# atendimento) sem passar do limite de ~20 MB de dados embutidos.
GEMINI_AUDIO_BATCH_BYTES = 10 * 1024 * 1024

GEMINI_AUDIO_BATCH_CHUNKS = 30


def _pending_audio_rows(attendance_id: str) -> list[dict[str, Any]]:
    with db() as conn:
        rows = conn.execute(
            """
            SELECT id, source, offset_seconds, rel_path, mime, size_bytes
            FROM audio_chunks
            WHERE attendance_id = ? AND transcribed = 0
            ORDER BY source, offset_seconds, chunk_index
            """,
            (attendance_id,),
        ).fetchall()

    return [dict(row) for row in rows]


def _batch_audio_rows(
    rows: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0

    for row in rows:
        if current and (
            row["source"] != current[0]["source"]
            or len(current) >= GEMINI_AUDIO_BATCH_CHUNKS
            or size + row["size_bytes"] > GEMINI_AUDIO_BATCH_BYTES
        ):
            batches.append(current)
            current, size = [], 0

        current.append(row)
        size += row["size_bytes"]

    if current:
        batches.append(current)

    return batches


def _audio_parts(batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []

    for number, row in enumerate(batch, start=1):
        try:
            data = (STORAGE_DIR / row["rel_path"]).read_bytes()
        except OSError:
            continue

        if not data:
            continue

        parts.append({"text": f"Trecho {number}:"})
        parts.append(
            {
                "inlineData": {
                    "mimeType": row["mime"] or "audio/webm",
                    "data": base64.b64encode(data).decode(),
                }
            }
        )

    return parts


def _store_gemini_batch(
    attendance_id: str,
    batch: list[dict[str, Any]],
    segments: list[dict[str, Any]],
) -> None:
    with db() as conn:
        if segments:
            insert_segments(conn, attendance_id, segments)

        conn.executemany(
            "UPDATE audio_chunks SET transcribed = 1 WHERE id = ?",
            [(row["id"],) for row in batch],
        )


# Uma trava por atendimento: a chamada periódica, a do Encerrar e a do
# Analisar nunca transcrevem os mesmos trechos ao mesmo tempo.
_transcription_locks: dict[str, asyncio.Lock] = {}


async def transcribe_pending_with_gemini(
    attendance_id: str,
    user_id: str,
) -> dict[str, Any]:
    """Transcreve com o Gemini os trechos de áudio ainda pendentes."""
    lock = _transcription_locks.setdefault(attendance_id, asyncio.Lock())

    async with lock:
        return await _transcribe_pending_locked(attendance_id, user_id)


def _pending_audio_count(attendance_id: str) -> int:
    with db() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM audio_chunks "
                "WHERE attendance_id = ? AND transcribed = 0",
                (attendance_id,),
            ).fetchone()[0]
        )


async def _transcribe_pending_locked(
    attendance_id: str,
    user_id: str,
) -> dict[str, Any]:
    rows = await run_in_threadpool(_pending_audio_rows, attendance_id)

    if not rows:
        return {"chunks": 0, "error": ""}

    api_key = await run_in_threadpool(
        effective_setting,
        "GEMINI_API_KEY",
        "GEMINI_API_KEY",
    )

    if not api_key:
        return {
            "chunks": 0,
            "error": (
                "Há áudio sem transcrição. Configure a chave do Gemini "
                "em Chaves API & Conta para transcrevê-lo."
            ),
        }

    done = 0

    for batch in _batch_audio_rows(rows):
        parts = await run_in_threadpool(_audio_parts, batch)
        source = batch[0]["source"]

        if not parts:
            await run_in_threadpool(
                _store_gemini_batch, attendance_id, batch, []
            )
            continue

        speaker = (
            "o CLIENTE (áudio do computador/ligação)"
            if source == "cliente"
            else "o TÉCNICO de suporte (microfone)"
        )

        prompt = f"""
Transcreva fielmente, em português do Brasil, os trechos de áudio
anexados. Eles são partes consecutivas de um atendimento de suporte
técnico, e a voz principal é de {speaker}.

Responda SOMENTE com JSON válido no formato:
{{"segmentos": [{{"trecho": 1, "inicio": 0.0, "fim": 4.2, "texto": "..."}}]}}

- "trecho": o número indicado no rótulo antes de cada áudio.
- "inicio" e "fim": segundos contados a partir do começo DAQUELE trecho.

REGRAS:
- Transcreva somente o que é falado. Não resuma, não corrija e não invente.
- Trecho com silêncio, ruído ou música: não gere segmento para ele.
- Fala inaudível: omita, não tente adivinhar.
- Divida falas longas em frases.
"""

        try:
            raw = await gemini_call(prompt, extra_parts=parts, label="transcrição")
        except HTTPException as exc:
            await run_in_threadpool(
                write_audit,
                user_id,
                "transcription_error",
                attendance_id,
                f"Gemini: {str(exc.detail)[:700]}",
            )
            # Interrompe: os trechos restantes continuam pendentes e
            # serão tentados de novo na próxima análise.
            return {
                "chunks": done,
                "error": (
                    "Falha ao transcrever o áudio com o Gemini: "
                    f"{str(exc.detail)[:400]}"
                ),
            }

        data = extract_json(raw)
        items = data.get("segmentos") if isinstance(data, dict) else None
        segments: list[dict[str, Any]] = []

        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue

            text_value = str(item.get("texto", "")).strip()

            try:
                number = int(item.get("trecho", 1))
                start = max(0.0, min(120.0, float(item.get("inicio") or 0)))
                end = item.get("fim")
                end = (
                    max(start, min(120.0, float(end)))
                    if end is not None
                    else None
                )
            except (TypeError, ValueError):
                continue

            if not text_value or not 1 <= number <= len(batch):
                continue

            offset = float(batch[number - 1]["offset_seconds"])

            segments.append(
                {
                    "source": source,
                    "start": round(offset + start, 2),
                    "end": (
                        round(offset + end, 2)
                        if end is not None
                        else None
                    ),
                    "text": text_value,
                }
            )

        await run_in_threadpool(
            _store_gemini_batch, attendance_id, batch, segments
        )

        done += len(batch)

    await run_in_threadpool(
        write_audit,
        user_id,
        "transcription_gemini",
        attendance_id,
        f"{done} trechos",
    )

    return {"chunks": done, "error": ""}
