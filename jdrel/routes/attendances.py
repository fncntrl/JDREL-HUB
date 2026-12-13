"""Rotas de atendimentos: criar, encerrar, listar, excluir e salvar o SGD."""

from __future__ import annotations

from datetime import datetime, timezone
import shutil
import sqlite3
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException

from jdrel.config import STORAGE_DIR, utc_now
from jdrel.database import db, load_segments, write_audit
from jdrel.deps import attendance_row, get_current_user
from jdrel.schemas import BulkDeleteInput, SgdSaveInput, SgdSummaryInput
from jdrel.services.central import _attendance_links, _links_summary
from jdrel.services.media import media_summary
from jdrel.services.transcription import _transcription_locks
from jdrel.utils import safe_json

router = APIRouter()


@router.post("/api/attendances")
def create_attendance(
    user: dict[str, str] = Depends(get_current_user),
):
    attendance_id = str(uuid.uuid4())
    now = utc_now()

    with db() as conn:
        conn.execute(
            """
            INSERT INTO attendances(
                id, user_id, started_at, created_at
            )
            VALUES(?,?,?,?)
            """,
            (
                attendance_id,
                user["id"],
                now,
                now,
            ),
        )

    write_audit(
        user["id"],
        "attendance_started",
        attendance_id,
    )

    return {
        "id": attendance_id,
        "started_at": now,
        "status": "em_andamento",
    }


@router.post("/api/attendances/{attendance_id}/finish")
def finish_attendance(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    row = attendance_row(attendance_id, user)

    if row["status"] != "finalizado":
        start = datetime.fromisoformat(row["started_at"])

        duration = max(
            0,
            (
                datetime.now(timezone.utc) - start
            ).total_seconds(),
        )

        with db() as conn:
            conn.execute(
                """
                UPDATE attendances
                SET ended_at = ?,
                    duration_seconds = ?,
                    status = 'finalizado'
                WHERE id = ?
                """,
                (
                    utc_now(),
                    duration,
                    attendance_id,
                ),
            )

        write_audit(
            user["id"],
            "attendance_finished",
            attendance_id,
        )

    return {"ok": True}


@router.get("/api/attendances")
def list_attendances(
    user: dict[str, str] = Depends(get_current_user),
):
    with db() as conn:
        if user["role"] == "admin":
            rows = conn.execute(
                """
                SELECT
                    a.id,
                    a.started_at,
                    a.ended_at,
                    a.duration_seconds,
                    a.status,
                    CASE WHEN u.deleted_at IS NULL THEN u.username
                         ELSE COALESCE(NULLIF(u.full_name, ''), 'Usuário') || ' (excluído)'
                    END AS username
                FROM attendances a
                JOIN users u ON a.user_id = u.id
                ORDER BY a.created_at DESC
                LIMIT 100
                """
            ).fetchall()

        else:
            rows = conn.execute(
                """
                SELECT
                    id,
                    started_at,
                    ended_at,
                    duration_seconds,
                    status
                FROM attendances
                WHERE user_id = ?
                ORDER BY created_at DESC
                LIMIT 100
                """,
                (user["id"],),
            ).fetchall()

        if user["role"] == "admin":
            total = conn.execute("SELECT COUNT(*) FROM attendances").fetchone()[0]
        else:
            total = conn.execute(
                "SELECT COUNT(*) FROM attendances WHERE user_id = ?",
                (user["id"],),
            ).fetchone()[0]

    return {
        "items": [
            dict(row)
            for row in rows
        ],
        "total": total,
    }


@router.delete("/api/attendances/{attendance_id}")
def delete_attendance(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    # Técnico exclui os próprios atendimentos; administrador, qualquer um.
    row = attendance_row(attendance_id, user)
    _delete_attendances([row], user)

    return {"ok": True}


def _delete_attendances(rows: list[sqlite3.Row], user: dict[str, str]) -> None:
    """Apaga os atendimentos do banco e seus arquivos (gravações e quadros)."""
    ids = [row["id"] for row in rows]

    with db() as conn:
        # Transcrição, trechos de áudio e versões do SGD saem em cascata.
        conn.executemany(
            "DELETE FROM attendances WHERE id = ?",
            [(attendance_id,) for attendance_id in ids],
        )

    for row in rows:
        folder = (STORAGE_DIR / row["id"]).resolve()

        if folder.parent == STORAGE_DIR and folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)

        _transcription_locks.pop(row["id"], None)

        write_audit(
            user["id"],
            "attendance_deleted",
            attendance_id=row["id"],
            detail=f"iniciado em {row['started_at']}",
        )


@router.post("/api/attendances/bulk-delete")
def bulk_delete_attendances(
    payload: BulkDeleteInput,
    user: dict[str, str] = Depends(get_current_user),
):
    if not payload.all and not payload.ids:
        raise HTTPException(
            status_code=400,
            detail="Selecione pelo menos um atendimento.",
        )

    # Técnico só alcança os próprios atendimentos; administrador, os de todos.
    scope = "" if user["role"] == "admin" else " AND user_id = ?"
    scope_args: list[Any] = [] if user["role"] == "admin" else [user["id"]]

    with db() as conn:
        if payload.all:
            rows = conn.execute(
                f"SELECT id, started_at FROM attendances WHERE 1 = 1{scope}",
                scope_args,
            ).fetchall()
        else:
            unique = list(dict.fromkeys(payload.ids))
            marks = ",".join("?" for _ in unique)
            rows = conn.execute(
                f"SELECT id, started_at FROM attendances "
                f"WHERE id IN ({marks}){scope}",
                [*unique, *scope_args],
            ).fetchall()

            if len(rows) != len(unique):
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Algum dos atendimentos selecionados não existe mais "
                        "ou não pertence a você. Atualize o histórico."
                    ),
                )

    excluded = set(payload.exclude_ids)
    rows = [row for row in rows if row["id"] not in excluded]

    if rows:
        _delete_attendances(rows, user)

    return {"ok": True, "deleted": len(rows)}


@router.get("/api/attendances/{attendance_id}")
def get_attendance(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    row = attendance_row(
        attendance_id,
        user,
    )

    return {
        "id": row["id"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "duration_seconds": row["duration_seconds"],
        "status": row["status"],
        "transcript": load_segments(attendance_id),
        "media": media_summary(attendance_id),
        "analysis": safe_json(
            row["analysis_json"],
            {},
        ),
        "articles": safe_json(
            row["central_json"],
            [],
        ),
        "sgd_text": row["sgd_text"],
        "sgd_module": row["sgd_module"],
        "sgd_subject": row["sgd_subject"],
        "sgd_question": row["sgd_question"],
        "central_links": _links_summary(_attendance_links(row)),
        "notes": row["notes"],
    }


@router.get("/api/attendances/{attendance_id}/versions")
def get_sgd_versions(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    attendance_row(
        attendance_id,
        user,
    )

    with db() as conn:
        rows = conn.execute(
            """
            SELECT id, label, created_at, content
            FROM sgd_versions
            WHERE attendance_id = ?
            ORDER BY created_at DESC
            LIMIT 30
            """,
            (attendance_id,),
        ).fetchall()

    return {
        "items": [
            dict(row)
            for row in rows
        ]
    }


@router.put("/api/attendances/{attendance_id}/sgd")
def save_sgd(
    attendance_id: str,
    payload: SgdSaveInput,
    user: dict[str, str] = Depends(get_current_user),
):
    attendance_row(
        attendance_id,
        user,
    )

    with db() as conn:
        latest = conn.execute(
            """
            SELECT content
            FROM sgd_versions
            WHERE attendance_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (attendance_id,),
        ).fetchone()

        conn.execute(
            """
            UPDATE attendances
            SET sgd_text = ?
            WHERE id = ?
            """,
            (
                payload.sgd_text,
                attendance_id,
            ),
        )

        if (
            not latest
            or latest["content"] != payload.sgd_text
        ):
            conn.execute(
                """
                INSERT INTO sgd_versions(
                    id, attendance_id, user_id,
                    content, label, created_at
                )
                VALUES(?,?,?,?,?,?)
                """,
                (
                    str(uuid.uuid4()),
                    attendance_id,
                    user["id"],
                    payload.sgd_text,
                    "Edição manual",
                    utc_now(),
                ),
            )

    write_audit(
        user["id"],
        "sgd_edited",
        attendance_id,
    )

    return {"ok": True}


@router.put("/api/attendances/{attendance_id}/sgd-summary")
def save_sgd_summary(
    attendance_id: str,
    payload: SgdSummaryInput,
    user: dict[str, str] = Depends(get_current_user),
):
    """Salva o assunto e a interpretação da dúvida editados pelo técnico."""
    attendance_row(attendance_id, user)

    with db() as conn:
        conn.execute(
            """
            UPDATE attendances
            SET sgd_module = ?, sgd_subject = ?, sgd_question = ?
            WHERE id = ?
            """,
            (
                payload.module.strip(),
                payload.subject.strip(),
                payload.question.strip(),
                attendance_id,
            ),
        )

    return {"ok": True}
