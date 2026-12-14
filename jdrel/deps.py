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

    Atrás do proxy do Railway, vale o ÚLTIMO endereço do X-Forwarded-For:
    é o que o próprio proxy acrescenta. Os anteriores vêm do navegador e
    podem ser inventados (o uvicorn com --forwarded-allow-ips='*' usa o
    primeiro, por isso não dá para confiar em request.client.host)."""
    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    last = forwarded.split(",")[-1].strip()

    if last:
        return last[:64]

    return request.client.host if request.client else "?"


def _mask_ip(ip: str) -> str:
    """Só o começo do IP (ex.: 203.0.x.x): suficiente para o diagnóstico."""
    if ":" in ip:
        return ":".join(ip.split(":")[:2]) + ":…"
    parts = ip.split(".")
    return ".".join(parts[:2] + ["x", "x"]) if len(parts) == 4 else "?"


def client_ip_diagnostic(request: Request) -> str:
    """DIAGNÓSTICO TEMPORÁRIO (auditoria, M3): como o proxy do Railway entrega
    o IP do cliente. Mostra a estrutura dos cabeçalhos, com IPs mascarados,
    para confirmar qual campo traz o IP real. Remover depois de confirmado."""
    forwarded = [part.strip() for part in ",".join(request.headers.getlist("x-forwarded-for")).split(",") if part.strip()]
    real = (request.headers.get("x-real-ip") or "").strip()
    if not real:
        real_pos = "ausente"
    elif forwarded and real == forwarded[-1]:
        real_pos = "igual ao último"
    elif forwarded and real == forwarded[0]:
        real_pos = "igual ao primeiro"
    else:
        real_pos = "diferente de todos"
    return (
        f"xff={len(forwarded)} endereço(s) [{', '.join(_mask_ip(p) for p in forwarded)}]; "
        f"x-real-ip {real_pos}; conexão={_mask_ip(request.client.host if request.client else '?')}"
    )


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
