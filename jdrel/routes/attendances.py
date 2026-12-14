"""Rotas de atendimentos: criar, encerrar, listar, excluir e salvar o SGD.

Também a Base de Procedimentos: o histórico de toda a equipe, em que cada
atendimento encerrado aparece para todos, com o registro SGD e a gravação da
tela (áudios e transcrição continuam só para o dono e o administrador)."""

from __future__ import annotations

from datetime import datetime, timezone
import shutil
import sqlite3
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from jdrel.config import STORAGE_DIR, utc_now
from jdrel.database import db, fold, load_segments, write_audit
from jdrel.deps import attendance_row, editable_attendance_row, get_current_user, require_admin
from jdrel.schemas import BulkDeleteInput, SgdSaveInput, SgdSummaryInput
from jdrel.services.central import _attendance_links, _links_summary
from jdrel.services.media import media_file, media_summary
from jdrel.services.ai_jobs import ai_running
from jdrel.services.modules import canonical_module, known_modules, module_queues
from jdrel.services.transcription import _transcription_locks
from jdrel.utils import MEDIA_SUFFIXES, safe_json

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


# Atendimento com menos de 30 s é descartado ao encerrar (teste ou clique sem
# querer). O servidor aceita até 45 s, pela demora do envio dos últimos trechos.
DISCARD_MAX_SECONDS = 45


@router.post("/api/attendances/{attendance_id}/discard")
def discard_attendance(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    """Apaga o atendimento curto que acabou de ser gravado (o próprio dono)."""
    row = attendance_row(attendance_id, user)

    if row["status"] == "finalizado":
        raise HTTPException(status_code=409, detail="Atendimento já encerrado: só o administrador pode excluí-lo.")

    elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(row["started_at"])).total_seconds()
    if elapsed > DISCARD_MAX_SECONDS:
        raise HTTPException(status_code=409, detail="Só atendimentos de poucos segundos podem ser descartados.")

    _delete_attendances([row], user, action="attendance_discarded")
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
    user: dict[str, str] = Depends(require_admin),
):
    # Só o administrador exclui atendimentos (a base é de toda a equipe).
    row = attendance_row(attendance_id, user)
    _delete_attendances([row], user)

    return {"ok": True}


def _delete_attendances(
    rows: list[sqlite3.Row], user: dict[str, str], action: str = "attendance_deleted"
) -> None:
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
            action,
            attendance_id=row["id"],
            detail=f"iniciado em {row['started_at']}",
        )


@router.post("/api/attendances/bulk-delete")
def bulk_delete_attendances(
    payload: BulkDeleteInput,
    user: dict[str, str] = Depends(require_admin),
):
    if not payload.all and not payload.ids:
        raise HTTPException(
            status_code=400,
            detail="Selecione pelo menos um atendimento.",
        )

    scope = ""
    scope_args: list[Any] = []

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
                        "Algum dos atendimentos selecionados não existe mais. "
                        "Atualize a lista."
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
    user: dict[str, str] = Depends(require_admin),
):
    """Atendimento completo (transcrição, análise, áudios): só administradores.
    Os técnicos veem o registro SGD e a gravação da tela pela Base."""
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
        "ai_running": ai_running(attendance_id),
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
    editable_attendance_row(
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
    editable_attendance_row(attendance_id, user)

    with db() as conn:
        conn.execute(
            """
            UPDATE attendances
            SET sgd_module = ?, sgd_subject = ?, sgd_question = ?
            WHERE id = ?
            """,
            (
                canonical_module(conn, payload.module) or "Geral",
                payload.subject.strip(),
                payload.question.strip(),
                attendance_id,
            ),
        )

    return {"ok": True}


# ---- Base de Procedimentos: histórico de toda a equipe ----

PROCEDURES_PER_PAGE = 30

# Nome de quem atendeu: o nome completo, senão o usuário; conta excluída
# aparece marcada.
_AUTHOR_SQL = """
    CASE WHEN u.deleted_at IS NULL THEN COALESCE(NULLIF(u.full_name, ''), u.username)
         ELSE COALESCE(NULLIF(u.full_name, ''), 'Usuário') || ' (excluído)'
    END
"""


def _procedures_scope(user: dict[str, str]) -> tuple[str, list[Any]]:
    """Encerrados aparecem para todos; em andamento, só para o dono e o admin."""
    if user["role"] == "admin":
        return "1 = 1", []
    return "(a.status = 'finalizado' OR a.user_id = ?)", [user["id"]]


def procedures_count(user: dict[str, str]) -> int:
    where, args = _procedures_scope(user)
    with db() as conn:
        return conn.execute(
            f"SELECT COUNT(*) FROM attendances a WHERE {where}", args
        ).fetchone()[0]


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


NO_QUEUE = "none"
GROUP_PREVIEW = 6


# O módulo do atendimento tem fila? (Painel › Filas › módulos)
_MODULE_MAPPED = (
    "EXISTS (SELECT 1 FROM queue_modules qm0 "
    "WHERE fold(qm0.module) = fold(a.sgd_module))"
)


def _procedures_filter(
    user: dict[str, str], q: str, queue: str, module: str = ""
) -> tuple[str, list[Any]]:
    """WHERE da base: visibilidade, pesquisa, módulo e fila."""
    where, args = _procedures_scope(user)
    term = q.strip()

    if term:
        fields = [
            "a.sgd_text", "a.sgd_module", "a.sgd_subject", "a.sgd_question",
            "u.full_name", "u.username",
        ]
        where += " AND (" + " OR ".join(
            f"COALESCE({field}, '') LIKE ? ESCAPE '\\'" for field in fields
        ) + ")"
        args = [*args, *([_like(term)] * len(fields))]

    if module.strip():
        where += " AND fold(a.sgd_module) = ?"
        args = [*args, fold(module)]

    # Fila do atendimento: a do módulo dele (ex.: Utilitários → SUtecnica).
    # Módulo sem fila definida: as filas de quem atendeu.
    if queue == NO_QUEUE:
        where += (
            f" AND NOT {_MODULE_MAPPED}"
            " AND NOT EXISTS (SELECT 1 FROM user_queues uq WHERE uq.user_id = a.user_id)"
        )
    elif queue:
        where += (
            " AND (EXISTS (SELECT 1 FROM queue_modules qm WHERE qm.queue_id = ?"
            " AND fold(qm.module) = fold(a.sgd_module))"
            f" OR (NOT {_MODULE_MAPPED} AND EXISTS (SELECT 1 FROM user_queues uq"
            " WHERE uq.user_id = a.user_id AND uq.queue_id = ?)))"
        )
        args = [*args, queue, queue]

    return where, args


def _query_procedures(
    conn: sqlite3.Connection,
    user: dict[str, str],
    where: str,
    args: list[Any],
    limit: int,
    offset: int = 0,
) -> tuple[int, list[dict[str, Any]]]:
    total = conn.execute(
        f"SELECT COUNT(*) FROM attendances a JOIN users u ON a.user_id = u.id WHERE {where}",
        args,
    ).fetchone()[0]

    rows = conn.execute(
        f"""
        SELECT
            a.id, a.user_id, a.started_at, a.ended_at, a.duration_seconds, a.status,
            COALESCE(a.sgd_module, '') AS sgd_module,
            COALESCE(a.sgd_subject, '') AS sgd_subject,
            COALESCE(a.sgd_question, '') AS sgd_question,
            COALESCE(a.sgd_text, '') <> '' AS has_sgd,
            {_AUTHOR_SQL} AS author
        FROM attendances a
        JOIN users u ON a.user_id = u.id
        WHERE {where}
        ORDER BY a.created_at DESC
        LIMIT ? OFFSET ?
        """,
        [*args, limit, offset],
    ).fetchall()

    queues_by_user: dict[str, list[str]] = {}
    authors = list({row["user_id"] for row in rows})
    if authors:
        marks = ",".join("?" for _ in authors)
        for link in conn.execute(
            f"""
            SELECT uq.user_id, q.name FROM user_queues uq
            JOIN queues q ON q.id = uq.queue_id
            WHERE uq.user_id IN ({marks})
            ORDER BY q.name COLLATE NOCASE
            """,
            authors,
        ):
            queues_by_user.setdefault(link["user_id"], []).append(link["name"])

    by_module = module_queues(conn)
    is_admin = user["role"] == "admin"
    items = []
    for row in rows:
        item = dict(row)
        author_id = item.pop("user_id")
        mine = author_id == user["id"]
        item["has_sgd"] = bool(item["has_sgd"])
        item["has_screen"] = media_file(item["id"], "screen_recording") is not None
        item["has_thumb"] = _first_frame(item["id"]) is not None
        item["ai_running"] = ai_running(item["id"])
        item["queues"] = by_module.get(fold(item["sgd_module"])) or queues_by_user.get(author_id, [])
        item["mine"] = mine
        # Abrir completo (gravações e transcrição): só o dono e o admin.
        item["can_open"] = is_admin
        items.append(item)

    return total, items


@router.get("/api/procedures")
def list_procedures(
    q: str = Query("", max_length=200),
    page: int = Query(1, ge=1, le=100000),
    queue: str = Query("", max_length=64),
    module: str = Query("", max_length=60),
    user: dict[str, str] = Depends(get_current_user),
):
    """Atendimentos da base (todos ou de uma fila), paginados."""
    where, args = _procedures_filter(user, q, queue, module)

    with db() as conn:
        total, items = _query_procedures(
            conn, user, where, args, PROCEDURES_PER_PAGE, (page - 1) * PROCEDURES_PER_PAGE
        )

    return {
        "items": items,
        "total": total,
        "page": page,
        "per_page": PROCEDURES_PER_PAGE,
        "can_delete": user["role"] == "admin",
    }


@router.get("/api/modules")
def list_modules(user: dict[str, str] = Depends(get_current_user)):
    """Nomes de módulo para sugerir ao editar o registro e para filtrar a base."""
    with db() as conn:
        return {"items": known_modules(conn)}


@router.get("/api/procedures/groups")
def procedure_groups(
    q: str = Query("", max_length=200),
    module: str = Query("", max_length=60),
    user: dict[str, str] = Depends(get_current_user),
):
    """A base agrupada por fila: as filas de quem atende, com os atendimentos
    mais recentes de cada uma. As filas do próprio usuário vêm primeiro."""
    with db() as conn:
        queues = conn.execute(
            """
            SELECT q.id, q.name,
                   EXISTS (SELECT 1 FROM user_queues uq
                           WHERE uq.queue_id = q.id AND uq.user_id = ?) AS mine
            FROM queues q
            """,
            (user["id"],),
        ).fetchall()

        groups = []
        for queue in queues:
            where, args = _procedures_filter(user, q, queue["id"], module)
            total, items = _query_procedures(conn, user, where, args, GROUP_PREVIEW)
            groups.append({
                "id": queue["id"], "name": queue["name"], "mine": bool(queue["mine"]),
                "total": total, "items": items,
            })

        where, args = _procedures_filter(user, q, NO_QUEUE, module)
        total, items = _query_procedures(conn, user, where, args, GROUP_PREVIEW)
        where, args = _procedures_filter(user, q, "", module)
        overall = conn.execute(
            f"SELECT COUNT(*) FROM attendances a JOIN users u ON a.user_id = u.id WHERE {where}",
            args,
        ).fetchone()[0]
        # Módulos com atendimentos visíveis (para o filtro), sem o próprio filtro.
        where, args = _procedures_filter(user, q, "")
        modules = [
            {"name": row[0], "total": row[1]}
            for row in conn.execute(
                f"""
                SELECT MIN(TRIM(a.sgd_module)) AS name, COUNT(*) FROM attendances a
                JOIN users u ON a.user_id = u.id
                WHERE {where} AND fold(a.sgd_module) <> ''
                GROUP BY fold(a.sgd_module)
                ORDER BY fold(a.sgd_module)
                """,
                args,
            )
        ]

    groups.sort(key=lambda g: (not g["mine"], g["name"].lower()))
    if total:
        groups.append({"id": NO_QUEUE, "name": "Sem fila", "mine": False, "total": total, "items": items})

    return {
        "groups": groups,
        "modules": modules,
        "total": overall,
        "preview": GROUP_PREVIEW,
        "can_delete": user["role"] == "admin",
    }


@router.get("/api/procedures/{attendance_id}")
def get_procedure(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    """O registro SGD e a gravação da tela de um atendimento encerrado, para
    qualquer pessoa da equipe. Sem áudios, transcrição, anotações nem análise."""
    row = _procedure_row(attendance_id, user)
    mine = row["user_id"] == user["id"]
    screen = media_file(attendance_id, "screen_recording")

    return {
        "id": row["id"],
        "author": row["author"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "duration_seconds": row["duration_seconds"],
        "status": row["status"],
        "sgd_text": row["sgd_text"] or "",
        "sgd_module": row["sgd_module"] or "",
        "sgd_subject": row["sgd_subject"] or "",
        "sgd_question": row["sgd_question"] or "",
        "mine": mine,
        "can_open": user["role"] == "admin",
        "ai_running": ai_running(attendance_id),
        "screen": {
            "url": f"/api/procedures/{attendance_id}/screen",
            "bytes": screen.stat().st_size,
            "duration": _screen_duration(screen),
        } if screen else None,
        "thumb_url": f"/api/procedures/{attendance_id}/thumb" if _first_frame(attendance_id) else None,
    }


def _procedure_row(attendance_id: str, user: dict[str, str]) -> sqlite3.Row:
    """Atendimento da base: encerrado vale para todos; em andamento, só para o
    dono e o administrador."""
    with db() as conn:
        row = conn.execute(
            f"""
            SELECT a.*, {_AUTHOR_SQL} AS author
            FROM attendances a JOIN users u ON a.user_id = u.id
            WHERE a.id = ?
            """,
            (attendance_id,),
        ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Atendimento não encontrado.")

    if row["status"] != "finalizado" and row["user_id"] != user["id"] and user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Você não tem acesso a este atendimento.")

    return row


def _screen_duration(screen) -> float | None:
    meta_path = screen.with_name("screen_recording.meta.json")
    meta = safe_json(meta_path.read_text(encoding="utf-8") if meta_path.exists() else "", {})
    return meta.get("duration") if isinstance(meta, dict) else None


FRAME_TYPES = {".png": "image/png", ".jpg": "image/jpeg"}


def _first_frame(attendance_id: str):
    """Primeiro quadro capturado da tela (capa do card), se houver."""
    folder = (STORAGE_DIR / attendance_id / "frames").resolve()
    if folder.parent.parent != STORAGE_DIR or not folder.is_dir():
        return None
    frames = sorted(
        path for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() in FRAME_TYPES
    )
    return frames[0] if frames else None


# Mesmos cuidados da rota de mídia do atendimento: tipo da lista fixa,
# sem cache compartilhado e "sandbox" se o arquivo for aberto direto.
_SAFE_MEDIA_HEADERS = {
    "Cache-Control": "private, no-store",
    "Content-Security-Policy": "sandbox",
    "X-Content-Type-Options": "nosniff",
}


@router.get("/api/procedures/{attendance_id}/screen")
def get_procedure_screen(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    """Gravação da tela, para a equipe assistir na Base de Procedimentos."""
    _procedure_row(attendance_id, user)
    path = media_file(attendance_id, "screen_recording")
    media_type = MEDIA_SUFFIXES.get(path.suffix.lower()) if path else None
    if not media_type:
        raise HTTPException(status_code=404, detail="Este atendimento não tem gravação da tela.")
    return FileResponse(path, media_type=media_type, headers=_SAFE_MEDIA_HEADERS)


@router.get("/api/procedures/{attendance_id}/thumb")
def get_procedure_thumb(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    """Capa do card: o primeiro quadro capturado da tela."""
    _procedure_row(attendance_id, user)
    frame = _first_frame(attendance_id)
    if not frame:
        raise HTTPException(status_code=404, detail="Sem imagem da tela.")
    return FileResponse(frame, media_type=FRAME_TYPES[frame.suffix.lower()], headers=_SAFE_MEDIA_HEADERS)
