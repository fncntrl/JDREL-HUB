"""Dependências das rotas: usuário logado, admin e acesso ao atendimento."""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timezone
import hashlib
import sqlite3
import threading
import time

from fastapi import Depends, HTTPException, Request

from jdrel.database import db


def client_ip(request: Request) -> str:
    """IP de quem fez a requisição, para os limites de tentativas.

    O proxy do Railway descarta o X-Forwarded-For e o X-Real-IP que o
    navegador manda e grava os seus: o X-Real-IP é o IP do cliente, e o
    X-Forwarded-For chega como [cliente, proxy interno] (conferido em
    produção em 14/12/2026). Por isso vale o X-Real-IP; o último endereço
    do X-Forwarded-For é o do próprio proxy, igual para todo mundo. Sem o
    X-Real-IP (site local, sem proxy), vale a conexão."""
    real = (request.headers.get("x-real-ip") or "").strip()

    if real:
        return real[:64]

    return request.client.host if request.client else "?"


AI_CALLS_PER_WINDOW = 40

AI_WINDOW_SECONDS = 10 * 60

_ai_calls: dict[str, deque[float]] = defaultdict(deque)

_ai_lock = threading.Lock()


def limit_ai_calls(user: dict[str, str]) -> None:
    """Limite por usuário das chamadas pagas ao Gemini (análise, registro,
    validação, sessão ao vivo): um uso normal fica bem abaixo; um script
    repetindo a chamada não gera custo sem fim."""
    now = time.monotonic()

    with _ai_lock:
        calls = _ai_calls[user["id"]]

        while calls and calls[0] < now - AI_WINDOW_SECONDS:
            calls.popleft()

        if len(calls) >= AI_CALLS_PER_WINDOW:
            raise HTTPException(
                status_code=429,
                detail="Muitas solicitações à IA em pouco tempo. Aguarde alguns minutos e tente de novo.",
            )

        calls.append(now)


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
                u.onboarded_at,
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
        # Conta nova: mostra o "como usar" e pede a fila no primeiro acesso.
        "needs_onboarding": not row["onboarded_at"],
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


# Depois de encerrado, o técnico ainda tem 1 hora para terminar o registro
# (o site envia a gravação e gera o SGD logo após o "Encerrar"). Passado esse
# tempo, alterar o atendimento, chamar a IA nele ou ler a transcrição de novo
# é só do administrador, que é quem abre o atendimento completo.
EDIT_WINDOW_SECONDS = 60 * 60


def editable_attendance_row(
    attendance_id: str,
    user: dict[str, str],
) -> sqlite3.Row:
    row = attendance_row(attendance_id, user)

    if user["role"] == "admin" or row["status"] != "finalizado" or not row["ended_at"]:
        return row

    ended = datetime.fromisoformat(row["ended_at"])

    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=timezone.utc)

    if (datetime.now(timezone.utc) - ended).total_seconds() > EDIT_WINDOW_SECONDS:
        raise HTTPException(
            status_code=403,
            detail=(
                "Este atendimento foi encerrado há mais de 1 hora: o registro "
                "fica na Base de Procedimentos e só um administrador pode alterá-lo."
            ),
        )

    return row
