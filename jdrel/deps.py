"""Dependências das rotas: usuário logado, admin e acesso ao atendimento."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import sqlite3

from fastapi import Depends, HTTPException, Request

from jdrel.database import db

def get_current_user(request: Request) -> dict[str, str]:
    token = request.cookies.get("jdrel_session")

    if not token:
        raise HTTPException(
            status_code=401,
            detail="Faça login para continuar.",
        )

    token_hash = hashlib.sha256(token.encode()).hexdigest()

    with db() as conn:
        row = conn.execute(
            """
            SELECT
                u.id,
                u.username,
                u.email,
                u.full_name,
                u.role,
                p.name AS profile_name,
                s.expires_at
            FROM web_sessions s
            JOIN users u ON u.id = s.user_id
            LEFT JOIN profiles p ON p.id = u.profile_id
            WHERE s.token_hash = ? AND u.active = 1
            """,
            (token_hash,),
        ).fetchone()

        if not row:
            raise HTTPException(
                status_code=401,
                detail="Sessão inválida.",
            )

        expires_at = datetime.fromisoformat(row["expires_at"])

        if expires_at < datetime.now(timezone.utc):
            conn.execute(
                "DELETE FROM web_sessions WHERE token_hash = ?",
                (token_hash,),
            )

            raise HTTPException(
                status_code=401,
                detail="Sua sessão expirou. Entre novamente.",
            )

    return {
        "id": row["id"],
        "username": row["username"],
        "email": row["email"] or "",
        "full_name": row["full_name"] or "",
        "role": row["role"],
        "profile_name": row["profile_name"] or "",
    }


def require_admin(
    user: dict[str, str] = Depends(get_current_user),
) -> dict[str, str]:
    if user["role"] != "admin":
        raise HTTPException(
            status_code=403,
            detail="Acesso restrito ao administrador.",
        )

    return user


def attendance_row(
    attendance_id: str,
    user: dict[str, str],
) -> sqlite3.Row:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM attendances WHERE id = ?",
            (attendance_id,),
        ).fetchone()

    if not row:
        raise HTTPException(
            status_code=404,
            detail="Atendimento não encontrado.",
        )

    if row["user_id"] != user["id"] and user["role"] != "admin":
        raise HTTPException(
            status_code=403,
            detail="Você não tem acesso a este atendimento.",
        )

    return row
