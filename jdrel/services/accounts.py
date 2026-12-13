"""Contas: e-mail corporativo e login com o Google (redirecionamento OAuth)."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import time
import uuid
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException, Request

from jdrel.config import ALLOWED_EMAIL_DOMAIN, utc_now
from jdrel.database import db
from jdrel.http_client import get_http_client
from jdrel.security import hash_password
from jdrel.settings_store import effective_setting

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"

GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}

GOOGLE_CALLBACK_PATH = "/api/auth/google/callback"

# Permissão só de ENVIAR e-mails (não lê a caixa de entrada).
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"


class AuthFlowError(Exception):
    """Falha no login com o Google. `code` vai para a URL (?auth_error=)
    e a tela de login mostra a mensagem correspondente."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def normalize_email(value: str) -> str:
    return (value or "").strip().lower()


def is_corporate_email(email: str) -> bool:
    """E-mail válido e do domínio da empresa (ex.: nome@jdrel.com.br)."""
    return bool(
        re.fullmatch(
            r"[a-z0-9][a-z0-9._%+\-]{0,63}@" + re.escape(ALLOWED_EMAIL_DOMAIN),
            normalize_email(email),
        )
    )


def corporate_email_or_400(value: str) -> str:
    email = normalize_email(value)

    if not is_corporate_email(email):
        raise HTTPException(
            status_code=400,
            detail=f"Use o seu e-mail corporativo (@{ALLOWED_EMAIL_DOMAIN}).",
        )

    return email


def public_base_url(request: Request) -> str:
    """Endereço público do site (links de e-mail e retorno do Google).

    APP_PUBLIC_URL fixa o endereço; sem ela, usa o da própria requisição
    (no Railway o https vem certo graças ao --proxy-headers)."""
    fixed = os.getenv("APP_PUBLIC_URL", "").strip().rstrip("/")
    return fixed or str(request.base_url).rstrip("/")


def email_link_base(request: Request) -> str:
    """Endereço usado nos links enviados por e-mail.

    Em produção exige APP_PUBLIC_URL: montado a partir do cabeçalho Host
    (que quem faz a requisição escolhe), o link de nova senha da vítima
    poderia apontar para o site de um atacante e entregar o token a ele."""
    production = os.getenv("APP_ENV", "development").lower() == "production"

    if production and not os.getenv("APP_PUBLIC_URL", "").strip():
        raise HTTPException(
            status_code=503,
            detail="O envio de links por e-mail precisa da variável APP_PUBLIC_URL. Fale com o administrador.",
        )

    return public_base_url(request)


def google_client_id() -> str:
    return effective_setting("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_ID").strip()


def google_client_secret() -> str:
    return effective_setting("GOOGLE_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET").strip()


def google_enabled() -> bool:
    return bool(google_client_id() and google_client_secret())


def google_authorize_url(redirect_uri: str, state: str, nonce: str, gmail: bool = False) -> str:
    """Página de login do Google. Com `gmail`, o administrador autoriza o
    site a enviar e-mails pela conta dele (token de longa duração)."""
    params = {
        "client_id": google_client_id(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        # Sugere só contas da empresa (o servidor confere de novo).
        "hd": ALLOWED_EMAIL_DOMAIN,
        "prompt": "select_account",
        "access_type": "online",
    }

    if gmail:
        params.update(
            scope=f"openid email {GMAIL_SEND_SCOPE}",
            # offline + consent: o Google devolve o refresh_token mesmo que a
            # conta já tenha autorizado antes.
            access_type="offline",
            prompt="consent select_account",
        )

    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_google_code(code: str, redirect_uri: str) -> str:
    """Troca o código devolvido pelo Google pelo id_token da conta."""
    return str((await exchange_google_code_full(code, redirect_uri))["id_token"])


async def exchange_google_code_full(code: str, redirect_uri: str) -> dict[str, Any]:
    """Resposta completa da troca do código (id_token, refresh_token, scope)."""
    try:
        response = await get_http_client().post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": google_client_id(),
                "client_secret": google_client_secret(),
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=15,
        )
    except httpx.HTTPError:
        raise AuthFlowError("google_unavailable")

    try:
        data = response.json()
    except ValueError:
        data = {}

    id_token = data.get("id_token") if isinstance(data, dict) else None

    if response.status_code != 200 or not id_token:
        raise AuthFlowError("google_invalid")

    return data


async def verify_google_credential(credential: str, nonce: str) -> dict[str, Any]:
    """Confere o id_token no Google (tokeninfo): assinatura, validade, para
    qual aplicação foi emitido (aud), nonce e e-mail verificado do domínio."""
    try:
        response = await get_http_client().post(
            GOOGLE_TOKENINFO_URL,
            data={"id_token": credential},
            timeout=15,
        )
    except httpx.HTTPError:
        raise AuthFlowError("google_unavailable")

    try:
        claims = response.json() if response.status_code == 200 else {}
    except ValueError:
        claims = {}

    if not isinstance(claims, dict):
        claims = {}

    try:
        expires = int(claims.get("exp", 0))
    except (TypeError, ValueError):
        expires = 0

    if (
        claims.get("aud") != google_client_id()
        or claims.get("iss") not in GOOGLE_ISSUERS
        or expires < time.time()
        or not claims.get("sub")
        or not nonce
        or not secrets.compare_digest(str(claims.get("nonce", "")), nonce)
    ):
        raise AuthFlowError("google_invalid")

    email = normalize_email(str(claims.get("email", "")))

    if str(claims.get("email_verified", "")).lower() != "true" or not is_corporate_email(email):
        raise AuthFlowError("google_domain")

    return {
        "sub": str(claims["sub"]),
        "email": email,
        "name": str(claims.get("name") or "").strip()[:120],
    }


def find_or_create_google_user(account: dict[str, Any]) -> tuple[sqlite3.Row, bool]:
    """Usuário da conta Google: pelo vínculo, pelo e-mail (vincula) ou novo
    (Técnico). Retorna (linha do usuário, criado agora)."""
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE google_sub = ?",
            (account["sub"],),
        ).fetchone() or conn.execute(
            "SELECT * FROM users WHERE email = ? COLLATE NOCASE",
            (account["email"],),
        ).fetchone()

        if row:
            if not row["active"]:
                raise AuthFlowError("inactive")

            if not row["email_verified"]:
                # Cadastro com senha que nunca foi confirmado: pode ter sido
                # feito por outra pessoa com este e-mail. O Google provou de
                # quem é o e-mail, então a senha desse cadastro deixa de valer.
                conn.execute(
                    "UPDATE users SET email_verified = 1, password_hash = ? WHERE id = ?",
                    (hash_password(secrets.token_urlsafe(32)), row["id"]),
                )
                conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (row["id"],))
                conn.execute(
                    "UPDATE email_verifications SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                    (utc_now(), row["id"]),
                )

            if row["google_sub"] != account["sub"]:
                conn.execute(
                    "UPDATE users SET google_sub = ?, email = COALESCE(email, ?) WHERE id = ?",
                    (account["sub"], account["email"], row["id"]),
                )

            if not row["full_name"] and account["name"]:
                conn.execute(
                    "UPDATE users SET full_name = ? WHERE id = ?",
                    (account["name"], row["id"]),
                )

            return conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone(), False

        user_id = str(uuid.uuid4())

        try:
            conn.execute(
                """
                INSERT INTO users(
                    id, username, email, google_sub, full_name, password_hash,
                    role, profile_id, created_at
                )
                VALUES(?,?,?,?,?,?,'tecnico','tecnico',?)
                """,
                (
                    user_id,
                    account["email"],
                    account["email"],
                    account["sub"],
                    account["name"] or account["email"].split("@")[0],
                    # Sem senha: entra pelo Google (pode criar uma em "Esqueci a senha").
                    hash_password(secrets.token_urlsafe(32)),
                    utc_now(),
                ),
            )
        except sqlite3.IntegrityError:
            raise AuthFlowError("conflict")

        return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone(), True
