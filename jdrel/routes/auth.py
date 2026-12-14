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

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response

from jdrel.config import ALLOWED_EMAIL_DOMAIN, APP_ENV, SESSION_HOURS, log, utc_now
from jdrel.database import db, purge_stale_registrations, write_audit
from jdrel.deps import client_ip, client_ip_diagnostic, get_current_user
from jdrel.schemas import (
    ConfirmEmailInput,
    ForgotPasswordInput,
    LoginInput,
    PresenceInput,
    RegisterInput,
    ResetPasswordInput,
)
from jdrel.security import hash_password, password_needs_rehash, verify_password
from jdrel.services.accounts import (
    GMAIL_SEND_SCOPE,
    GOOGLE_CALLBACK_PATH,
    AuthFlowError,
    corporate_email_or_400,
    email_link_base,
    exchange_google_code,
    exchange_google_code_full,
    find_or_create_google_user,
    google_authorize_url,
    google_enabled,
    is_corporate_email,
    normalize_email,
    public_base_url,
    verify_google_credential,
)
from jdrel.services.mailer import (
    MailError,
    account_exists_email,
    email_confirmation_email,
    mail_configured,
    password_reset_email,
    save_gmail_connection,
    send_mail,
)
from jdrel.services.presence import _presence, _presence_lock, _presence_saved, presence_clear, presence_online

router = APIRouter()


LOGIN_MAX_FAILURES = 8  # mesmo IP + mesmo usuário

LOGIN_MAX_PER_IP = 30  # mesmo IP, usuários variados (tentar senhas em várias contas)

LOGIN_MAX_PER_USER = 50  # mesmo usuário, de IPs variados

LOGIN_WINDOW_SECONDS = 15 * 60

_login_failures: dict[str, deque[float]] = defaultdict(deque)

# Hash fictício: usuário inexistente também passa pelo PBKDF2, então o
# tempo de resposta não revela quais usuários existem.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))

_login_lock = threading.Lock()


def _login_keys(request: Request, username: str) -> list[tuple[str, int]]:
    """Chaves do limite de tentativas, cada uma com o seu máximo.

    O bloqueio principal é por IP + usuário: errar a senha do "admin"
    de propósito trava só quem está errando, não o administrador de
    verdade. O limite só por usuário é bem maior e exige muitos IPs."""
    ip = client_ip(request)
    user = username.lower()
    return [
        (f"ipuser:{ip}:{user}", LOGIN_MAX_FAILURES),
        (f"ip:{ip}", LOGIN_MAX_PER_IP),
        (f"user:{user}", LOGIN_MAX_PER_USER),
    ]


def _login_blocked(keys: list[tuple[str, int]]) -> list[str]:
    """Chaves que já passaram do limite (lista vazia: pode tentar)."""
    cutoff = time.monotonic() - LOGIN_WINDOW_SECONDS
    blocked: list[str] = []

    with _login_lock:
        for key, limit in keys:
            # .get: só consultar não cria entrada (o dicionário não cresce
            # a cada usuário digitado).
            attempts = _login_failures.get(key)

            if attempts is None:
                continue

            while attempts and attempts[0] < cutoff:
                attempts.popleft()

            if not attempts:
                _login_failures.pop(key, None)
            elif len(attempts) >= limit:
                blocked.append(key)

    return blocked


KNOWN_IP_DAYS = 30


def _ip_hash(ip: str) -> str:
    # Só o hash: o IP em si (dado pessoal) não fica no banco.
    return hashlib.sha256(f"jdrel-login-ip:{ip}".encode()).hexdigest()


def _known_ip(user_id: str, ip: str) -> bool:
    """A conta já entrou com sucesso a partir deste IP nos últimos 30 dias?"""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KNOWN_IP_DAYS)).isoformat()
    with db() as conn:
        return bool(
            conn.execute(
                "SELECT 1 FROM login_known_ips WHERE user_id = ? AND ip_hash = ? AND last_success_at >= ?",
                (user_id, _ip_hash(ip), cutoff),
            ).fetchone()
        )


def _remember_ip(user_id: str, ip: str) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KNOWN_IP_DAYS)).isoformat()
    with db() as conn:
        conn.execute(
            """
            INSERT INTO login_known_ips(user_id, ip_hash, last_success_at) VALUES (?, ?, ?)
            ON CONFLICT(user_id, ip_hash) DO UPDATE SET last_success_at = excluded.last_success_at
            """,
            (user_id, _ip_hash(ip), utc_now()),
        )
        conn.execute("DELETE FROM login_known_ips WHERE user_id = ? AND last_success_at < ?", (user_id, cutoff))


LOGIN_BLOCKED_DETAIL = (
    "Muitas tentativas de login. Aguarde alguns minutos e tente novamente "
    "(ou use Entrar com o Google ou Esqueci a senha)."
)


def _login_register_failure(keys: list[tuple[str, int]]) -> None:
    now = time.monotonic()

    with _login_lock:
        # Muitos IPs/usuários diferentes: descarta as entradas já vencidas.
        if len(_login_failures) > 5000:
            cutoff = now - LOGIN_WINDOW_SECONDS
            for stale in [k for k, v in _login_failures.items() if not v or v[-1] < cutoff]:
                _login_failures.pop(stale, None)

        for key, _ in keys:
            _login_failures[key].append(now)


def _login_reset(keys: list[tuple[str, int]]) -> None:
    """Login certo: zera as falhas deste IP com este usuário (as outras
    chaves continuam contando, senão um login válido apagaria um ataque)."""
    with _login_lock:
        _login_failures.pop(keys[0][0], None)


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
        onboarded = conn.execute(
            "SELECT onboarded_at FROM users WHERE id = ?",
            (row["id"],),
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
                "needs_onboarding": not (onboarded and onboarded["onboarded_at"]),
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

    ip = client_ip(request)
    # DIAGNÓSTICO TEMPORÁRIO (auditoria, M3): remover depois de confirmar o IP real.
    log.info("DIAGNOSTICO-IP login: %s", client_ip_diagnostic(request))
    keys = _login_keys(request, identifier)
    blocked = _login_blocked(keys)
    user_key = keys[-1][0]

    if any(key != user_key for key in blocked):
        raise HTTPException(status_code=429, detail=LOGIN_BLOCKED_DETAIL)

    # Conta travada por erros vindos de vários IPs (ataque distribuído ou
    # alguém tentando travar o dono): só a senha certa, e vinda de um IP de
    # onde a conta já entrou antes, passa. Qualquer outro caso recebe o mesmo
    # 429, então o atacante não descobre se acertou a senha.
    user_locked = user_key in blocked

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

    if user_locked and not (row and row["active"] and password_ok and _known_ip(row["id"], ip)):
        _login_register_failure(keys)
        raise HTTPException(status_code=429, detail=LOGIN_BLOCKED_DETAIL)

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

    # Cadastro feito pela própria pessoa: só entra depois de confirmar que o
    # e-mail é dela (a senha já foi conferida: não revela contas).
    if not row["email_verified"]:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Confirme o seu e-mail antes de entrar: abra o link que enviamos para {row['email']}. "
                "Não chegou? Confira o spam ou faça o cadastro de novo com o mesmo e-mail "
                "para receber outro link."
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

    # Hash antigo (menos iterações): refeito agora que temos a senha certa.
    if password_needs_rehash(row["password_hash"]):
        with db() as conn:
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(payload.password), row["id"]),
            )

    _remember_ip(row["id"], ip)
    response = _open_session(row)
    write_audit(row["id"], "login")

    return response


_register_attempts: dict[str, deque[float]] = defaultdict(deque)

REGISTER_MAX_PER_IP = 20


CONFIRM_HOURS = 24

CONFIRM_MAX_PER_EMAIL = 3  # e-mails de confirmação por hora

REGISTER_DUPLICATE = "Já existe uma conta com este e-mail. Use Entrar (ou Entrar com o Google)."


@router.post("/api/register")
def register(payload: RegisterInput, request: Request):
    """Cadastro pelo próprio colaborador, com o e-mail corporativo.

    A conta só passa a valer depois que a pessoa abre o link enviado para o
    e-mail: sem isso, qualquer um criaria conta com o e-mail de um colega
    (e ficaria com acesso a ela quando o colega entrasse pelo Google)."""
    ip = client_ip(request)
    now = time.monotonic()

    with _login_lock:
        attempts = _register_attempts[ip]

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

    if not mail_configured():
        raise HTTPException(
            status_code=503,
            detail=(
                "O cadastro com senha precisa do envio de e-mail, que ainda não foi "
                "configurado. Use Criar conta com o Google ou fale com o administrador."
            ),
        )

    link_base = email_link_base(request)

    if not _reset_allowed(f"confirm:{email}", CONFIRM_MAX_PER_EMAIL, 3600):
        raise HTTPException(
            status_code=429,
            detail="Já enviamos vários links para este e-mail. Aguarde um pouco e confira o spam.",
        )

    token = secrets.token_urlsafe(32)
    # Calculado sempre (mesmo se a conta já existir): o tempo de resposta
    # não revela se o e-mail tem cadastro.
    password_hash = hash_password(payload.password)
    created = False
    existing_owner = None

    try:
        with db() as conn:
            purge_stale_registrations(conn)
            existing = conn.execute(
                "SELECT id, full_name, active, email_verified FROM users WHERE email = ? COLLATE NOCASE",
                (email,),
            ).fetchone()

            if existing and (existing["email_verified"] or not existing["active"]):
                # Conta já existe: a resposta é a mesma de um cadastro novo
                # (não revela quem tem conta); o dono recebe um aviso.
                existing_owner = existing
                user_id = existing["id"]
            elif existing:
                # Cadastro ainda não confirmado: quem confirmar pelo e-mail
                # fica com a conta (nome e senha do cadastro mais recente).
                user_id = existing["id"]
                conn.execute(
                    "UPDATE users SET full_name = ?, password_hash = ? WHERE id = ?",
                    (full_name, password_hash, user_id),
                )
                conn.execute(
                    "UPDATE email_verifications SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                    (utc_now(), user_id),
                )
            else:
                user_id = str(uuid.uuid4())
                created = True
                conn.execute(
                    """
                    INSERT INTO users(
                        id, username, email, full_name, password_hash, role,
                        profile_id, created_at, email_verified
                    )
                    VALUES(?,?,?,?,?,'tecnico','tecnico',?,0)
                    """,
                    (user_id, email, email, full_name, password_hash, utc_now()),
                )

            if not existing_owner:
                conn.execute(
                    """
                    INSERT INTO email_verifications(id, user_id, token_hash, expires_at, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        user_id,
                        hashlib.sha256(token.encode()).hexdigest(),
                        (datetime.now(timezone.utc) + timedelta(hours=CONFIRM_HOURS)).isoformat(),
                        utc_now(),
                    ),
                )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=REGISTER_DUPLICATE)

    if existing_owner and existing_owner["active"]:
        subject, text, html_body = account_exists_email(existing_owner["full_name"] or "", link_base)
    elif existing_owner:
        subject = None  # conta desativada: não envia nada, mas responde igual
    else:
        link = f"{link_base}/?confirm={token}"
        subject, text, html_body = email_confirmation_email(full_name, link, CONFIRM_HOURS)

    try:
        if subject:
            send_mail(email, subject, text, html_body)
    except MailError as exc:
        log.warning("Cadastro: falha ao enviar a confirmação: %s", exc)
        if created:
            # Sem o e-mail, o cadastro não tem como ser confirmado: desfaz
            # (não deixa conta pendente acumulando no banco).
            with db() as conn:
                conn.execute("DELETE FROM users WHERE id = ? AND email_verified = 0", (user_id,))
        raise HTTPException(
            status_code=502,
            detail="Não foi possível enviar o e-mail de confirmação agora. Tente de novo em alguns minutos.",
        )

    write_audit(user_id, "user_register_existing" if existing_owner else "user_registered", detail=email)

    return {
        "ok": True,
        "pending": True,
        "message": (
            f"Enviamos um e-mail para {email}. Se for um cadastro novo, abra o link em até "
            f"{CONFIRM_HOURS} horas para ativar a conta (confira também o spam)."
        ),
    }


@router.post("/api/register/confirm")
def confirm_email(payload: ConfirmEmailInput):
    """Link do e-mail de cadastro: ativa a conta e já entra."""
    token_hash = hashlib.sha256(payload.token.encode()).hexdigest()

    with db() as conn:
        found = conn.execute(
            """
            SELECT v.id, v.user_id, v.expires_at, v.used_at, u.active
            FROM email_verifications v
            JOIN users u ON u.id = v.user_id
            WHERE v.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()

        if (
            not found
            or found["used_at"]
            or not found["active"]
            or datetime.fromisoformat(found["expires_at"]) < datetime.now(timezone.utc)
        ):
            raise HTTPException(
                status_code=400,
                detail="Este link de confirmação expirou ou já foi usado. Faça o cadastro de novo para receber outro.",
            )

        conn.execute(
            "UPDATE email_verifications SET used_at = ? WHERE id = ?",
            (utc_now(), found["id"]),
        )
        conn.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (found["user_id"],))
        row = conn.execute("SELECT * FROM users WHERE id = ?", (found["user_id"],)).fetchone()

    response = _open_session(row)
    write_audit(row["id"], "email_confirmed", detail=row["email"] or "")
    return response


OAUTH_COOKIE = "jdrel_oauth"

# Cookie próprio do "Conectar Gmail" (mesmo endereço de volta do login).
GMAIL_COOKIE = "jdrel_oauth_gmail"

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


def _gmail_redirect(result: str) -> RedirectResponse:
    """Volta ao site depois do "Conectar Gmail"; o painel mostra o resultado."""
    response = RedirectResponse(f"/?gmail={result}", status_code=303)
    response.delete_cookie(GMAIL_COOKIE, path="/api/auth/google")
    return response


@router.get("/api/auth/google/gmail/start")
def gmail_start(request: Request):
    """Painel › Integrações › Conectar Gmail: o administrador autoriza o
    site a enviar e-mails pela conta Google dele (o Railway bloqueia SMTP)."""
    try:
        user = get_current_user(request)
    except HTTPException:
        return _gmail_redirect("expired")

    if user["role"] != "admin":
        return _gmail_redirect("forbidden")

    if not google_enabled():
        return _gmail_redirect("google_off")

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    redirect_uri = public_base_url(request) + GOOGLE_CALLBACK_PATH

    response = RedirectResponse(google_authorize_url(redirect_uri, state, nonce, gmail=True), status_code=303)
    response.set_cookie(
        GMAIL_COOKIE,
        f"{state}.{nonce}",
        httponly=True,
        secure=(APP_ENV == "production"),
        samesite="lax",
        max_age=OAUTH_COOKIE_SECONDS,
        path="/api/auth/google",
    )
    return response


async def _gmail_callback(request: Request, code: str, error: str, nonce: str) -> RedirectResponse:
    if error:
        return _gmail_redirect("cancelled")

    # Quem volta precisa continuar logado como administrador.
    try:
        user = await run_in_threadpool(get_current_user, request)
    except HTTPException:
        return _gmail_redirect("expired")

    if user["role"] != "admin":
        return _gmail_redirect("forbidden")

    if not code or len(code) > 2048:
        return _gmail_redirect("invalid")

    try:
        data = await exchange_google_code_full(code, public_base_url(request) + GOOGLE_CALLBACK_PATH)
        account = await verify_google_credential(str(data["id_token"]), nonce)
    except AuthFlowError as exc:
        return _gmail_redirect("domain" if exc.code == "google_domain" else "invalid")

    # A pessoa pode desmarcar a permissão de envio na tela do Google.
    if GMAIL_SEND_SCOPE not in str(data.get("scope", "")).split():
        return _gmail_redirect("scope")

    refresh_token = data.get("refresh_token")

    if not refresh_token:
        return _gmail_redirect("invalid")

    await run_in_threadpool(save_gmail_connection, account["email"], str(refresh_token))
    await run_in_threadpool(write_audit, user["id"], "gmail_connected", None, account["email"])
    return _gmail_redirect("connected")


@router.get("/api/auth/google/callback")
async def google_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
):
    """Volta do Google: confere, entra (ou cria a conta) e abre o site.
    Também recebe a volta do "Conectar Gmail" (cookie e state próprios)."""
    gmail_state, _, gmail_nonce = (request.cookies.get(GMAIL_COOKIE) or "").partition(".")

    if gmail_state and state and secrets.compare_digest(gmail_state, state):
        return await _gmail_callback(request, code, error, gmail_nonce)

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


def _send_reset_mail(user_id: str, email: str, subject: str, text: str, html_body: str) -> None:
    """Envia o link de nova senha (em segundo plano, depois da resposta)."""
    try:
        send_mail(email, subject, text, html_body)
        write_audit(user_id, "password_reset_requested")
    except MailError as exc:
        # O administrador confere o envio com o e-mail de teste do painel.
        log.warning("Recuperação de senha: falha ao enviar o link: %s", exc)
        write_audit(user_id, "password_reset_mail_failed", None, str(exc)[:300])


@router.post("/api/password/forgot")
async def forgot_password(payload: ForgotPasswordInput, request: Request, background: BackgroundTasks):
    if not await run_in_threadpool(mail_configured):
        raise HTTPException(
            status_code=503,
            detail=(
                "A recuperação de senha por e-mail ainda não foi configurada. "
                "Fale com o administrador."
            ),
        )

    link_base = email_link_base(request)
    ip = client_ip(request)
    email = normalize_email(payload.email)

    if not _reset_allowed(f"ip:{ip}", RESET_MAX_PER_IP, LOGIN_WINDOW_SECONDS):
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
        link = f"{link_base}/?reset={token}"
        subject, text, html_body = password_reset_email(row["full_name"], link, RESET_MINUTES)
        # Envio depois da resposta: o SMTP leva segundos, e esperar por ele só
        # quando a conta existe revelaria, pelo tempo, quais e-mails têm conta.
        background.add_task(_send_reset_mail, row["id"], email, subject, text, html_body)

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
        # Quem abriu o link provou que o e-mail é seu: vale como confirmação.
        conn.execute(
            "UPDATE users SET password_hash = ?, email_verified = 1 WHERE id = ?",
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
