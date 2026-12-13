"""Rotas de login, logout, usuário atual e presença."""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import hashlib
import secrets
import sqlite3
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response

from jdrel.config import ALLOWED_EMAIL_DOMAIN, APP_ENV, SESSION_HOURS, log, utc_now
from jdrel.database import db, write_audit
from jdrel.deps import get_current_user
from jdrel.schemas import ForgotPasswordInput, LoginInput, PresenceInput, RegisterInput, ResetPasswordInput
from jdrel.security import hash_password, verify_password
from jdrel.services.accounts import (
    GOOGLE_CALLBACK_PATH,
    AuthFlowError,
    corporate_email_or_400,
    exchange_google_code,
    find_or_create_google_user,
    google_authorize_url,
    google_enabled,
    is_corporate_email,
    normalize_email,
    public_base_url,
    verify_google_credential,
)
from jdrel.services.mailer import MailError, mail_configured, password_reset_email, send_mail
from jdrel.services.presence import _presence, _presence_lock, _presence_saved, presence_clear, presence_online

router = APIRouter()


LOGIN_MAX_FAILURES = 8

LOGIN_WINDOW_SECONDS = 15 * 60

_login_failures: dict[str, deque[float]] = defaultdict(deque)

# Hash fictício: usuário inexistente também passa pelo PBKDF2, então o
# tempo de resposta não revela quais usuários existem.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))

_login_lock = threading.Lock()


def _login_keys(request: Request, username: str) -> list[str]:
    client_ip = request.client.host if request.client else "?"
    return [f"ip:{client_ip}", f"user:{username.lower()}"]


def _login_blocked(keys: list[str]) -> bool:
    cutoff = time.monotonic() - LOGIN_WINDOW_SECONDS

    with _login_lock:
        for key in keys:
            # .get: só consultar não cria entrada (o dicionário não cresce
            # a cada usuário digitado).
            attempts = _login_failures.get(key)

            if attempts is None:
                continue

            while attempts and attempts[0] < cutoff:
                attempts.popleft()

            if not attempts:
                _login_failures.pop(key, None)
            elif len(attempts) >= LOGIN_MAX_FAILURES:
                return True

    return False


def _login_register_failure(keys: list[str]) -> None:
    now = time.monotonic()

    with _login_lock:
        # Muitos IPs/usuários diferentes: descarta as entradas já vencidas.
        if len(_login_failures) > 5000:
            cutoff = now - LOGIN_WINDOW_SECONDS
            for stale in [k for k, v in _login_failures.items() if not v or v[-1] < cutoff]:
                _login_failures.pop(stale, None)

        for key in keys:
            _login_failures[key].append(now)


def _login_reset(keys: list[str]) -> None:
    with _login_lock:
        for key in keys:
            _login_failures.pop(key, None)


def _open_session(row, response: Response | None = None) -> Response:
    """Cria a sessão (cookie) do usuário. Sem `response`, devolve os dados
    dele em JSON; com ela (ex.: redirecionamento), só grava o cookie."""
    token = secrets.token_urlsafe(40)
    token_hash = hashlib.sha256(token.encode()).hexdigest()

    expires = datetime.now(timezone.utc) + timedelta(
        hours=SESSION_HOURS
    )

    with db() as conn:
        conn.execute(
            """
            INSERT INTO web_sessions(
                id, user_id, token_hash, expires_at
            )
            VALUES(?,?,?,?)
            """,
            (
                str(uuid.uuid4()),
                row["id"],
                token_hash,
                expires.isoformat(),
            ),
        )

        profile = conn.execute(
            "SELECT name FROM profiles WHERE id = ?",
            (row["profile_id"],),
        ).fetchone()

    response = response or JSONResponse(
        {
            "user": {
                "id": row["id"],
                "username": row["username"],
                "email": row["email"] or "",
                "full_name": row["full_name"] or "",
                "role": row["role"],
                "profile_name": profile["name"] if profile else "",
            }
        }
    )

    response.set_cookie(
        "jdrel_session",
        token,
        httponly=True,
        secure=(APP_ENV == "production"),
        samesite="lax",
        max_age=SESSION_HOURS * 3600,
        path="/",
    )

    return response


@router.get("/api/auth/config")
def auth_config():
    """Público (tela de login): domínio aceito e se o login com o Google está ativo."""
    return {
        "email_domain": ALLOWED_EMAIL_DOMAIN,
        "google_enabled": google_enabled(),
    }


# Rota síncrona: o FastAPI a executa em thread separada, então o PBKDF2
# (310 mil iterações) não trava o loop de eventos dos outros usuários.
@router.post("/api/login")
def login(payload: LoginInput, request: Request):
    identifier = payload.username.strip()
    by_email = "@" in identifier

    if by_email:
        identifier = normalize_email(identifier)

    keys = _login_keys(request, identifier)

    if _login_blocked(keys):
        raise HTTPException(
            status_code=429,
            detail=(
                "Muitas tentativas de login. "
                "Aguarde alguns minutos e tente novamente."
            ),
        )

    with db() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE email = ? COLLATE NOCASE"
            if by_email
            else "SELECT * FROM users WHERE username = ?",
            (identifier,),
        ).fetchone()

    password_ok = verify_password(
        payload.password,
        row["password_hash"] if row else _DUMMY_HASH,
    )

    if not row or not row["active"] or not password_ok:
        _login_register_failure(keys)

        raise HTTPException(
            status_code=401,
            detail=(
                "E-mail ou senha inválidos."
                if by_email
                else "Usuário ou senha inválidos."
            ),
        )

    # Só administradores entram pelo nome de usuário; os demais, pelo
    # e-mail corporativo (a senha já foi conferida: não revela contas).
    if not by_email and row["role"] != "admin":
        raise HTTPException(
            status_code=403,
            detail=(
                f"Entre com o seu e-mail corporativo (@{ALLOWED_EMAIL_DOMAIN}). "
                + (
                    f"O seu é {row['email']}."
                    if row["email"]
                    else "Peça ao administrador para cadastrar o seu e-mail."
                )
            ),
        )

    _login_reset(keys)
    response = _open_session(row)
    write_audit(row["id"], "login")

    return response


_register_attempts: dict[str, deque[float]] = defaultdict(deque)

REGISTER_MAX_PER_IP = 20


@router.post("/api/register")
def register(payload: RegisterInput, request: Request):
    """Cadastro pelo próprio colaborador, com o e-mail corporativo.
    A conta já nasce ativa, com o perfil Técnico."""
    client_ip = request.client.host if request.client else "?"
    now = time.monotonic()

    with _login_lock:
        attempts = _register_attempts[client_ip]

        while attempts and attempts[0] < now - LOGIN_WINDOW_SECONDS:
            attempts.popleft()

        if len(attempts) >= REGISTER_MAX_PER_IP:
            raise HTTPException(
                status_code=429,
                detail="Muitos cadastros a partir desta rede. Aguarde alguns minutos.",
            )

        attempts.append(now)

    email = corporate_email_or_400(payload.email)
    full_name = " ".join(payload.full_name.split())

    if len(full_name) < 2:
        raise HTTPException(status_code=400, detail="Informe o seu nome completo.")

    user_id = str(uuid.uuid4())

    try:
        with db() as conn:
            conn.execute(
                """
                INSERT INTO users(
                    id, username, email, full_name, password_hash, role,
                    profile_id, created_at
                )
                VALUES(?,?,?,?,?,'tecnico','tecnico',?)
                """,
                (user_id, email, email, full_name, hash_password(payload.password), utc_now()),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe uma conta com este e-mail. Use Entrar (ou Entrar com o Google).",
        )

    response = _open_session(row)
    write_audit(user_id, "user_registered", detail=email)

    return response


OAUTH_COOKIE = "jdrel_oauth"

OAUTH_COOKIE_SECONDS = 600


def _login_redirect(error: str = "") -> RedirectResponse:
    """Volta para o site; com erro, a tela de login mostra a mensagem."""
    response = RedirectResponse("/" + (f"?auth_error={error}" if error else ""), status_code=303)
    response.delete_cookie(OAUTH_COOKIE, path="/api/auth/google")
    return response


@router.get("/api/auth/google/start")
def google_start(request: Request):
    """Botão "Entrar com o Google": leva para a página de login do Google."""
    if not google_enabled():
        return _login_redirect("google_off")

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    redirect_uri = public_base_url(request) + GOOGLE_CALLBACK_PATH

    response = RedirectResponse(google_authorize_url(redirect_uri, state, nonce), status_code=303)
    # state confere que a volta é deste navegador; nonce, que o token é deste login.
    response.set_cookie(
        OAUTH_COOKIE,
        f"{state}.{nonce}",
        httponly=True,
        secure=(APP_ENV == "production"),
        samesite="lax",
        max_age=OAUTH_COOKIE_SECONDS,
        path="/api/auth/google",
    )
    return response


@router.get("/api/auth/google/callback")
async def google_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
):
    """Volta do Google: confere, entra (ou cria a conta) e abre o site."""
    if error:
        return _login_redirect("google_cancelled")

    saved_state, _, nonce = (request.cookies.get(OAUTH_COOKIE) or "").partition(".")

    if not saved_state or not state or not secrets.compare_digest(saved_state, state):
        return _login_redirect("google_expired")

    if not code or len(code) > 2048:
        return _login_redirect("google_invalid")

    if not google_enabled():
        return _login_redirect("google_off")

    try:
        redirect_uri = public_base_url(request) + GOOGLE_CALLBACK_PATH
        id_token = await exchange_google_code(code, redirect_uri)
        account = await verify_google_credential(id_token, nonce)
        row, created = await run_in_threadpool(find_or_create_google_user, account)
    except AuthFlowError as exc:
        return _login_redirect(exc.code)

    response = await run_in_threadpool(_open_session, row, _login_redirect())
    await run_in_threadpool(
        write_audit,
        row["id"],
        "user_registered_google" if created else "login_google",
        None,
        account["email"],
    )
    return response


# ------------------------------------------------------------
# Esqueci a senha: link por e-mail, válido por 30 min, uso único.
# ------------------------------------------------------------
RESET_MINUTES = 30

RESET_MAX_PER_EMAIL = 3  # por hora

RESET_MAX_PER_IP = 20  # a cada 15 min

_reset_requests: dict[str, deque[float]] = defaultdict(deque)

FORGOT_MESSAGE = (
    "Se o e-mail estiver cadastrado, você vai receber um link para criar "
    "uma nova senha em alguns minutos. Confira também a caixa de spam."
)


def _reset_allowed(key: str, limit: int, window: float) -> bool:
    now = time.monotonic()

    with _login_lock:
        attempts = _reset_requests[key]

        while attempts and attempts[0] < now - window:
            attempts.popleft()

        if len(attempts) >= limit:
            return False

        attempts.append(now)
        return True


@router.post("/api/password/forgot")
async def forgot_password(payload: ForgotPasswordInput, request: Request):
    if not await run_in_threadpool(mail_configured):
        raise HTTPException(
            status_code=503,
            detail=(
                "A recuperação de senha por e-mail ainda não foi configurada. "
                "Fale com o administrador."
            ),
        )

    client_ip = request.client.host if request.client else "?"
    email = normalize_email(payload.email)

    if not _reset_allowed(f"ip:{client_ip}", RESET_MAX_PER_IP, LOGIN_WINDOW_SECONDS):
        raise HTTPException(
            status_code=429,
            detail="Muitos pedidos a partir desta rede. Aguarde alguns minutos.",
        )

    # Limite por e-mail: estourado, responde igual (não revela nada).
    if not is_corporate_email(email) or not _reset_allowed(f"email:{email}", RESET_MAX_PER_EMAIL, 3600):
        return {"ok": True, "message": FORGOT_MESSAGE}

    token = secrets.token_urlsafe(32)

    def _create() -> sqlite3.Row | None:
        with db() as conn:
            row = conn.execute(
                "SELECT id, full_name FROM users WHERE email = ? COLLATE NOCASE AND active = 1",
                (email,),
            ).fetchone()

            if not row:
                return None

            # Um link novo invalida os anteriores.
            conn.execute(
                "UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                (utc_now(), row["id"]),
            )
            conn.execute(
                """
                INSERT INTO password_resets(id, user_id, token_hash, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    row["id"],
                    hashlib.sha256(token.encode()).hexdigest(),
                    (datetime.now(timezone.utc) + timedelta(minutes=RESET_MINUTES)).isoformat(),
                    utc_now(),
                ),
            )
            return row

    row = await run_in_threadpool(_create)

    if row:
        link = f"{public_base_url(request)}/?reset={token}"
        subject, text, html_body = password_reset_email(row["full_name"], link, RESET_MINUTES)

        try:
            await run_in_threadpool(send_mail, email, subject, text, html_body)
            await run_in_threadpool(write_audit, row["id"], "password_reset_requested")
        except MailError as exc:
            # A resposta continua igual (avisar aqui revelaria que a conta
            # existe); o administrador confere o envio com o e-mail de teste.
            log.warning("Recuperação de senha: falha ao enviar o link: %s", exc)
            await run_in_threadpool(write_audit, row["id"], "password_reset_mail_failed", None, str(exc)[:300])

    return {"ok": True, "message": FORGOT_MESSAGE}


@router.post("/api/password/reset")
def reset_password(payload: ResetPasswordInput):
    token_hash = hashlib.sha256(payload.token.encode()).hexdigest()
    now = datetime.now(timezone.utc)

    with db() as conn:
        reset = conn.execute(
            """
            SELECT r.id, r.user_id, r.expires_at, r.used_at, u.active
            FROM password_resets r
            JOIN users u ON u.id = r.user_id
            WHERE r.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()

        if (
            not reset
            or reset["used_at"]
            or not reset["active"]
            or datetime.fromisoformat(reset["expires_at"]) < now
        ):
            raise HTTPException(
                status_code=400,
                detail="Este link expirou ou já foi usado. Peça um novo em Esqueci a senha.",
            )

        conn.execute(
            "UPDATE password_resets SET used_at = ? WHERE id = ?",
            (utc_now(), reset["id"]),
        )
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(payload.password), reset["user_id"]),
        )
        # Senha nova: encerra as sessões abertas em outros lugares.
        conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (reset["user_id"],))
        row = conn.execute("SELECT * FROM users WHERE id = ?", (reset["user_id"],)).fetchone()

    presence_clear(row["id"])
    response = _open_session(row)
    write_audit(row["id"], "password_reset_done")
    return response


@router.post("/api/logout")
def logout(request: Request):
    token = request.cookies.get("jdrel_session")

    if token:
        token_hash = hashlib.sha256(token.encode()).hexdigest()

        with db() as conn:
            row = conn.execute(
                """
                SELECT user_id
                FROM web_sessions
                WHERE token_hash = ?
                """,
                (token_hash,),
            ).fetchone()

            conn.execute(
                "DELETE FROM web_sessions WHERE token_hash = ?",
                (token_hash,),
            )

        if row:
            presence_clear(row["user_id"])
            write_audit(row["user_id"], "logout")

    response = JSONResponse({"ok": True})
    response.delete_cookie("jdrel_session", path="/")

    return response


@router.get("/api/me")
def me(
    user: dict[str, str] = Depends(get_current_user),
):
    return {"user": user}


@router.post("/api/presence")
def presence(
    payload: PresenceInput,
    user: dict[str, str] = Depends(get_current_user),
):
    now = time.monotonic()
    save_last_seen = False

    with _presence_lock:
        tabs = _presence.setdefault(user["id"], {})

        if payload.online:
            # Limite de abas por usuário, para não crescer sem controle.
            if payload.tab_id not in tabs and len(tabs) >= 20:
                tabs.pop(min(tabs, key=tabs.get), None)

            tabs[payload.tab_id] = now
        else:
            tabs.pop(payload.tab_id, None)

        # "Visto por último" vai para o banco no máximo uma vez por minuto.
        if now - _presence_saved.get(user["id"], 0) >= 60 or not payload.online:
            _presence_saved[user["id"]] = now
            save_last_seen = True

    if save_last_seen:
        with db() as conn:
            conn.execute(
                "UPDATE users SET last_seen_at = ? WHERE id = ?",
                (utc_now(), user["id"]),
            )

    if user["role"] == "admin":
        # O menu do admin mostra quantas pessoas estão online agora.
        with _presence_lock:
            user_ids = list(_presence)

        return {
            "ok": True,
            "online_count": sum(1 for uid in user_ids if presence_online(uid)),
        }

    return {"ok": True}
