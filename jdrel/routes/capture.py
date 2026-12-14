"""Rotas da captura: áudio, quadros da tela, gravações e transcrição."""

from __future__ import annotations

import base64
import httpx
import json
import math
import shutil
from pathlib import Path
import re
import time

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from jdrel.config import DEFAULT_GEMINI_LIVE_MODEL, DEFAULT_GROQ_MODEL, GEMINI_LIVE_WS_URL, MAX_AUDIO_MB, MAX_VIDEO_MB, STORAGE_DIR, log, utc_now
from jdrel.database import db, insert_segments, load_segments, write_audit
from jdrel.deps import attendance_row, editable_attendance_row, get_current_user, limit_ai_calls, require_admin
from jdrel.http_client import get_http_client
from jdrel.schemas import FramesInput, LiveSegmentsInput
from jdrel.services.media import AUDIO_MEDIA_KINDS, MEDIA_KINDS, media_file
from jdrel.services.transcription import _pending_audio_count, _utc_iso, gemini_live_setup, transcribe_pending_with_gemini
from jdrel.settings_store import effective_setting
from jdrel.utils import MEDIA_SUFFIXES, attendance_dir, media_suffix, safe_json

router = APIRouter()

# Espaço mínimo que sempre fica livre no disco (banco e áudio dos atendimentos).
MIN_FREE_DISK_MB = 100



@router.post("/api/attendances/{attendance_id}/transcribe")
async def transcribe_chunk(
    attendance_id: str,
    source: str = Form(...),
    offset_seconds: float = Form(0),
    chunk_index: int = Form(0),
    live: int = Form(0),
    audio: UploadFile = File(...),
    user: dict[str, str] = Depends(get_current_user),
):
    if source not in {"cliente", "tecnico"}:
        raise HTTPException(
            status_code=400,
            detail="Fonte de áudio inválida.",
        )

    # "inf"/"nan" passam pelo Form(float) e quebravam a gravação do trecho.
    if not math.isfinite(offset_seconds) or not 0 <= offset_seconds <= 86400 or not 0 <= chunk_index <= 100000:
        raise HTTPException(
            status_code=422,
            detail="Tempo ou número do trecho inválido.",
        )

    await run_in_threadpool(editable_attendance_row, attendance_id, user)

    # Lê no máximo o limite + 1 byte: um trecho gigante não vai inteiro
    # para a memória antes de ser recusado.
    data = await audio.read(MAX_AUDIO_MB * 1024 * 1024 + 1)

    if not data:
        return {
            "saved": False,
            "transcribed": False,
            "text": "",
        }

    if len(data) > MAX_AUDIO_MB * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=f"O trecho excede {MAX_AUDIO_MB} MB.",
        )

    suffix = media_suffix(
        audio.filename or "audio.webm",
        audio.content_type or "audio/webm",
    )

    if not suffix:
        raise HTTPException(
            status_code=400,
            detail="Formato de áudio não aceito.",
        )

    def _save_chunk() -> Path:
        folder = attendance_dir(attendance_id) / f"audio_{source}"
        folder.mkdir(parents=True, exist_ok=True)

        chunk_path = folder / (
            f"{int(chunk_index):05d}_"
            f"{int(time.time() * 1000)}{suffix}"
        )

        chunk_path.write_bytes(data)
        return chunk_path

    path = await run_in_threadpool(_save_chunk)

    mime = (
        (audio.content_type or "audio/webm").split(";")[0].strip()
        or "audio/webm"
    )

    def _register_chunk() -> int:
        with db() as conn:
            cursor = conn.execute(
                """
                INSERT INTO audio_chunks(
                    attendance_id, source, chunk_index, offset_seconds,
                    rel_path, mime, size_bytes, transcribed, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attendance_id,
                    source,
                    int(chunk_index),
                    float(offset_seconds),
                    path.relative_to(STORAGE_DIR).as_posix(),
                    mime,
                    len(data),
                    # Trecho já coberto pela transcrição ao vivo.
                    1 if live else 0,
                    utc_now(),
                ),
            )
            # Após um INSERT o lastrowid sempre existe; o "or 0" só
            # satisfaz a tipagem (o tipo declarado é int | None).
            return int(cursor.lastrowid or 0)

    chunk_id = await run_in_threadpool(_register_chunk)

    if live:
        return {
            "saved": True,
            "transcribed": False,
            "live": True,
            "text": "",
        }

    api_key = await run_in_threadpool(
        effective_setting,
        "GROQ_API_KEY",
        "GROQ_API_KEY",
    )

    if not api_key:
        return {
            "saved": True,
            "transcribed": False,
            "pending": True,
            "text": "",
            "message": (
                "Áudio salvo. O Gemini transcreve automaticamente "
                "a cada 30 segundos e ao encerrar o atendimento."
            ),
        }

    model = await run_in_threadpool(
        effective_setting,
        "GROQ_MODEL",
        "GROQ_MODEL",
        DEFAULT_GROQ_MODEL,
    )

    try:
        response = await get_http_client().post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={
                "Authorization": f"Bearer {api_key}",
            },
            data={
                "model": model,
                "language": "pt",
                "response_format": "verbose_json",
                "timestamp_granularities[]": "segment",
                "temperature": "0",
            },
            files={
                "file": (
                    path.name,
                    data,
                    audio.content_type or "audio/webm",
                ),
            },
            timeout=120,
        )

        if response.status_code >= 400:
            # O texto do provedor fica só no registro interno (auditoria).
            await run_in_threadpool(
                write_audit,
                user["id"],
                "transcription_error",
                attendance_id,
                f"Groq {response.status_code}: {response.text[:700]}",
            )
            detail = f"A Groq recusou a transcrição (erro {response.status_code})."

            return {
                "saved": True,
                "transcribed": False,
                "pending": True,
                "text": "",
                "message": (
                    detail
                    + " O trecho ficou salvo e será transcrito "
                    "pelo Gemini na análise."
                ),
            }

        result = response.json()

    except httpx.HTTPError as exc:
        log.warning("Groq: falha de conexão: %s", exc)
        return {
            "saved": True,
            "transcribed": False,
            "pending": True,
            "text": "",
            "message": (
                "Não foi possível acessar a Groq. O trecho ficou salvo e será "
                "transcrito pelo Gemini na análise."
            ),
        }

    segments = []
    raw_segments = result.get("segments") or []

    if raw_segments:
        for seg in raw_segments:
            segments.append(
                {
                    "source": source,
                    "start": round(
                        float(offset_seconds)
                        + float(seg.get("start", 0)),
                        2,
                    ),
                    "end": round(
                        float(offset_seconds)
                        + float(seg.get("end", 0)),
                        2,
                    ),
                    "text": str(
                        seg.get("text", "")
                    ).strip(),
                }
            )

    elif result.get("text", "").strip():
        segments.append(
            {
                "source": source,
                "start": round(float(offset_seconds), 2),
                "end": None,
                "text": result["text"].strip(),
            }
        )

    def _store_segments() -> None:
        # Inserção incremental: sem ler/regravar a transcrição inteira,
        # e sem risco de perder trechos que chegam ao mesmo tempo.
        with db() as conn:
            if segments:
                insert_segments(conn, attendance_id, segments)

            # Trecho processado pela Groq (mesmo que só tivesse silêncio).
            conn.execute(
                "UPDATE audio_chunks SET transcribed = 1 WHERE id = ?",
                (chunk_id,),
            )

        if segments:
            write_audit(
                user["id"],
                "transcription_chunk",
                attendance_id,
                f"{source}: {len(segments)} segmentos",
            )

    await run_in_threadpool(_store_segments)

    return {
        "saved": True,
        "transcribed": True,
        "text": result.get("text", ""),
        "segments": segments,
    }


@router.post("/api/attendances/{attendance_id}/frames")
def save_frames(
    attendance_id: str,
    payload: FramesInput,
    user: dict[str, str] = Depends(get_current_user),
):
    editable_attendance_row(attendance_id, user)

    folder = attendance_dir(attendance_id) / "frames"
    folder.mkdir(parents=True, exist_ok=True)

    saved = []

    for idx, frame in enumerate(payload.frames[:16]):
        match = re.match(
            r"^data:image/(jpeg|jpg|png);base64,(.+)$",
            frame.data_url,
        )

        if not match:
            continue

        try:
            raw = base64.b64decode(
                match.group(2),
                validate=True,
            )
        except Exception:
            continue

        if len(raw) > 2 * 1024 * 1024:
            continue

        ext = (
            "png"
            if match.group(1) == "png"
            else "jpg"
        )

        name = (
            f"frame_{idx:02d}_"
            f"{int(frame.second)}s.{ext}"
        )

        (folder / name).write_bytes(raw)

        saved.append(
            {
                "name": name,
                "second": frame.second,
            }
        )

    write_audit(
        user["id"],
        "frames_saved",
        attendance_id,
        f"{len(saved)} quadros",
    )

    return {"saved": saved}


@router.post("/api/attendances/{attendance_id}/files/{kind}")
def upload_attendance_file(
    attendance_id: str,
    kind: str,
    file: UploadFile = File(...),
    peaks: str = Form(""),
    duration: float = Form(0),
    user: dict[str, str] = Depends(get_current_user),
):
    if kind not in MEDIA_KINDS:
        raise HTTPException(
            status_code=400,
            detail="Tipo de arquivo não permitido.",
        )

    if not math.isfinite(duration):
        duration = 0.0

    editable_attendance_row(attendance_id, user)

    suffix = media_suffix(
        file.filename or "media.webm",
        file.content_type or MEDIA_KINDS[kind],
    )

    if not suffix:
        raise HTTPException(
            status_code=400,
            detail="Formato não aceito. Envie a gravação em áudio ou vídeo (webm, mp4, ogg, wav, mp3).",
        )

    folder = attendance_dir(attendance_id)

    # Remove versão anterior do mesmo tipo (ex.: extensão diferente).
    previous = media_file(attendance_id, kind)

    path = folder / (kind + suffix)

    # Grava em blocos de 1 MB: o vídeo nunca fica inteiro na memória.
    limit = MAX_VIDEO_MB * 1024 * 1024

    # Espaço livre: o banco fica no mesmo disco (Volume do Railway) e para
    # de gravar se ele lotar, derrubando o sistema para todos.
    disk_budget = shutil.disk_usage(folder).free - MIN_FREE_DISK_MB * 1024 * 1024

    if disk_budget <= 0:
        raise HTTPException(
            status_code=507,
            detail="O servidor está sem espaço para gravações. Avise o administrador.",
        )
    tmp_path = path.with_name(path.name + ".part")
    total = 0

    try:
        with tmp_path.open("wb") as out:
            while chunk := file.file.read(1024 * 1024):
                total += len(chunk)

                if total > limit:
                    raise HTTPException(
                        status_code=413,
                        detail=f"A gravação excede {MAX_VIDEO_MB} MB.",
                    )

                if total > disk_budget:
                    raise HTTPException(
                        status_code=507,
                        detail="O servidor está sem espaço para esta gravação. Avise o administrador.",
                    )

                out.write(chunk)

        if previous and previous != path:
            previous.unlink(missing_ok=True)

        tmp_path.replace(path)

    finally:
        tmp_path.unlink(missing_ok=True)

    if kind == "screen_recording":
        (folder / "screen_recording.meta.json").write_text(
            json.dumps({"duration": round(max(0.0, duration), 2) or None}),
            encoding="utf-8",
        )

    if kind in AUDIO_MEDIA_KINDS:
        # Amplitudes (0..1) para desenhar a forma de onda sem decodificar o áudio.
        parsed = safe_json(peaks, [])
        clean_peaks = [
            round(min(1.0, max(0.0, float(v))), 3)
            for v in (parsed if isinstance(parsed, list) else [])[:2000]
            if isinstance(v, (int, float))
        ]

        (folder / f"{kind}.peaks.json").write_text(
            json.dumps(
                {
                    "peaks": clean_peaks,
                    "duration": round(max(0.0, duration), 2) or None,
                }
            ),
            encoding="utf-8",
        )

    write_audit(
        user["id"],
        f"{kind}_saved",
        attendance_id,
        f"{total} bytes",
    )

    return {
        "saved": True,
        "bytes": total,
        "file": path.name,
    }


@router.get("/api/attendances/{attendance_id}/media/{kind}")
def get_attendance_media(
    attendance_id: str,
    kind: str,
    user: dict[str, str] = Depends(require_admin),
):
    """Áudios e gravação completos: só administradores (a tela, para a equipe,
    sai por /api/procedures/{id}/screen). Durante o atendimento, o técnico
    ouve as prévias direto do navegador."""
    if kind not in MEDIA_KINDS:
        raise HTTPException(status_code=404, detail="Mídia não encontrada.")

    attendance_row(attendance_id, user)

    path = media_file(attendance_id, kind)

    # Tipo sempre da lista fixa: um arquivo antigo com outra extensão
    # (ex.: .html enviado antes da correção) nunca é servido.
    media_type = MEDIA_SUFFIXES.get(path.suffix.lower()) if path else None

    if not media_type:
        raise HTTPException(status_code=404, detail="Mídia não encontrada.")

    if kind in AUDIO_MEDIA_KINDS:
        media_type = media_type.replace("video/", "audio/")

    # FileResponse aceita requisições Range: o player consegue avançar/voltar.
    # "sandbox": mesmo aberto direto no navegador, o arquivo não roda scripts.
    return FileResponse(
        path,
        media_type=media_type,
        headers={
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.post("/api/attendances/{attendance_id}/live-token")
async def create_live_token(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    """Token temporário (uso único) para o navegador abrir a sessão ao vivo.

    A chave do Gemini nunca sai do servidor; o token só permite iniciar
    uma sessão de transcrição com a configuração travada abaixo.
    """
    await run_in_threadpool(editable_attendance_row, attendance_id, user)
    limit_ai_calls(user)

    api_key = await run_in_threadpool(
        effective_setting,
        "GEMINI_API_KEY",
        "GEMINI_API_KEY",
    )

    if not api_key:
        raise HTTPException(
            status_code=503,
            detail=(
                "Configure a chave do Gemini em Chaves API & Conta "
                "para a transcrição ao vivo."
            ),
        )

    model = await run_in_threadpool(
        effective_setting,
        "GEMINI_LIVE_MODEL",
        "GEMINI_LIVE_MODEL",
        DEFAULT_GEMINI_LIVE_MODEL,
    )
    setup = gemini_live_setup(model)

    try:
        response = await get_http_client().post(
            "https://generativelanguage.googleapis.com/v1beta/auth_tokens",
            headers={"x-goog-api-key": api_key},
            json={
                "uses": 1,
                "expireTime": _utc_iso(15 * 60),
                "newSessionExpireTime": _utc_iso(60),
                "bidiGenerateContentSetup": setup,
            },
            timeout=20,
        )
    except httpx.HTTPError as exc:
        log.warning("Gemini Live: falha de conexão: %s", exc)
        raise HTTPException(
            status_code=502,
            detail="Não foi possível contatar o Gemini agora. Tente de novo em instantes.",
        )

    if response.status_code >= 400:
        # Detalhe do provedor só no log do servidor, não para o navegador.
        log.warning("Gemini Live recusou o token (%s): %s", response.status_code, response.text[:400])
        raise HTTPException(
            status_code=502,
            detail=f"O Gemini recusou a sessão ao vivo (erro {response.status_code}).",
        )

    token = (response.json() or {}).get("name", "")

    if not token:
        raise HTTPException(
            status_code=502,
            detail="O Gemini não retornou o token da sessão ao vivo.",
        )

    return {"token": token, "ws_url": GEMINI_LIVE_WS_URL, "setup": setup}


@router.post("/api/attendances/{attendance_id}/live-segments")
def save_live_segments(
    attendance_id: str,
    payload: LiveSegmentsInput,
    user: dict[str, str] = Depends(get_current_user),
):
    editable_attendance_row(attendance_id, user)

    segments = [
        segment.model_dump()
        for segment in payload.segments
        if segment.text.strip()
    ]

    if segments:
        with db() as conn:
            insert_segments(conn, attendance_id, segments)

    return {"saved": len(segments)}


@router.post("/api/attendances/{attendance_id}/transcribe-pending")
async def transcribe_pending(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    await run_in_threadpool(editable_attendance_row, attendance_id, user)

    result = await transcribe_pending_with_gemini(attendance_id, user["id"])

    return {
        "segments": await run_in_threadpool(load_segments, attendance_id),
        "chunks": result["chunks"],
        "error": result["error"],
        "pending": await run_in_threadpool(
            _pending_audio_count, attendance_id
        ),
    }
