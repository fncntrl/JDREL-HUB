
from __future__ import annotations

import base64
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
import functools
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import asyncio
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# ============================================================
# CONFIGURAÇÕES
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
# override=False: variáveis do ambiente (Railway/Docker) têm prioridade sobre o .env.
load_dotenv(BASE_DIR / ".env", override=False)

DEFAULT_GROQ_MODEL = "whisper-large-v3-turbo"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
# Modelo de transcrição ao vivo (Live API, WebSocket).
DEFAULT_GEMINI_LIVE_MODEL = "gemini-3.5-transcribe-live"
GEMINI_LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService."
    "BidiGenerateContentConstrained"
)
DEFAULT_CENTRAL_URL = (
    "https://suporte.dominioatendimento.com/central/faces/central-solucoes.html"
)

DATA_DIR = Path(os.getenv("APP_DATA_DIR", BASE_DIR / "data")).resolve()
STORAGE_DIR = Path(os.getenv("APP_STORAGE_DIR", BASE_DIR / "storage")).resolve()

DB_PATH = DATA_DIR / "app.db"

MAX_AUDIO_MB = int(os.getenv("MAX_AUDIO_UPLOAD_MB", "24"))
MAX_VIDEO_MB = int(os.getenv("MAX_VIDEO_UPLOAD_MB", "500"))
SESSION_HOURS = int(os.getenv("SESSION_HOURS", "12"))

APP_ENV = os.getenv("APP_ENV", "development").lower()

DATA_DIR.mkdir(parents=True, exist_ok=True)
STORAGE_DIR.mkdir(parents=True, exist_ok=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ============================================================
# BANCO DE DADOS
# ============================================================

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _migration_1_transcript_segments(conn: sqlite3.Connection) -> None:
    """Segmentos da transcrição em tabela própria (inserção incremental)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS transcript_segments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attendance_id TEXT NOT NULL
                REFERENCES attendances(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            start REAL NOT NULL DEFAULT 0,
            "end" REAL,
            text TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_segments_attendance
        ON transcript_segments(attendance_id, start);
        """
    )

    rows = conn.execute(
        "SELECT id, transcript_json FROM attendances "
        "WHERE transcript_json NOT IN ('', '[]')"
    ).fetchall()

    for row in rows:
        segments = safe_json(row["transcript_json"], [])

        if isinstance(segments, list):
            insert_segments(conn, row["id"], segments)

    conn.execute("UPDATE attendances SET transcript_json = '[]'")


def _migration_2_knowledge_fts(conn: sqlite3.Connection) -> None:
    """Índice de texto completo (FTS5) da base de conhecimento."""
    conn.executescript(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
            title,
            body,
            content='knowledge_docs',
            content_rowid='rowid',
            tokenize='unicode61 remove_diacritics 2'
        );

        CREATE TRIGGER IF NOT EXISTS knowledge_docs_ai
        AFTER INSERT ON knowledge_docs BEGIN
            INSERT INTO knowledge_fts(rowid, title, body)
            VALUES (new.rowid, new.title, new.body);
        END;

        CREATE TRIGGER IF NOT EXISTS knowledge_docs_ad
        AFTER DELETE ON knowledge_docs BEGIN
            INSERT INTO knowledge_fts(knowledge_fts, rowid, title, body)
            VALUES ('delete', old.rowid, old.title, old.body);
        END;

        CREATE TRIGGER IF NOT EXISTS knowledge_docs_au
        AFTER UPDATE ON knowledge_docs BEGIN
            INSERT INTO knowledge_fts(knowledge_fts, rowid, title, body)
            VALUES ('delete', old.rowid, old.title, old.body);
            INSERT INTO knowledge_fts(rowid, title, body)
            VALUES (new.rowid, new.title, new.body);
        END;

        INSERT INTO knowledge_fts(knowledge_fts) VALUES ('rebuild');
        """
    )


def _migration_3_audio_chunks(conn: sqlite3.Connection) -> None:
    """Registro de cada trecho de áudio, para transcrever depois os que faltarem."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS audio_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attendance_id TEXT NOT NULL
                REFERENCES attendances(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            chunk_index INTEGER NOT NULL DEFAULT 0,
            offset_seconds REAL NOT NULL DEFAULT 0,
            rel_path TEXT NOT NULL,
            mime TEXT NOT NULL DEFAULT 'audio/webm',
            size_bytes INTEGER NOT NULL DEFAULT 0,
            transcribed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_audio_chunks_pending
        ON audio_chunks(attendance_id, transcribed, source, offset_seconds);
        """
    )


def _migration_4_sgd_summary(conn: sqlite3.Connection) -> None:
    """Módulo, assunto e interpretação da dúvida gerados junto com o SGD."""
    for column in ("sgd_module", "sgd_subject", "sgd_question"):
        conn.execute(
            f"ALTER TABLE attendances ADD COLUMN {column} "
            "TEXT NOT NULL DEFAULT ''"
        )


def _migration_5_central_links(conn: sqlite3.Connection) -> None:
    """Links de artigos da Central informados pelo técnico no atendimento."""
    conn.execute(
        "ALTER TABLE attendances ADD COLUMN central_links "
        "TEXT NOT NULL DEFAULT '[]'"
    )


MIGRATIONS = [
    _migration_1_transcript_segments,
    _migration_2_knowledge_fts,
    _migration_3_audio_chunks,
    _migration_4_sgd_summary,
    _migration_5_central_links,
]


def run_migrations(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]

    for version, migration in enumerate(MIGRATIONS, start=1):
        if version > current:
            migration(conn)
            conn.execute(f"PRAGMA user_version = {version}")


def insert_segments(
    conn: sqlite3.Connection,
    attendance_id: str,
    segments: list[dict[str, Any]],
) -> None:
    conn.executemany(
        """
        INSERT INTO transcript_segments(
            attendance_id, source, start, "end", text
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (
                attendance_id,
                str(seg.get("source", "")),
                float(seg.get("start") or 0),
                seg.get("end"),
                str(seg.get("text", "")),
            )
            for seg in segments
            if isinstance(seg, dict)
        ],
    )


def load_segments(attendance_id: str) -> list[dict[str, Any]]:
    with db() as conn:
        rows = conn.execute(
            """
            SELECT source, start, "end", text
            FROM transcript_segments
            WHERE attendance_id = ?
            ORDER BY start, source, id
            """,
            (attendance_id,),
        ).fetchall()

    return [dict(row) for row in rows]


def init_db() -> None:
    with db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'tecnico',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS web_sessions (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT UNIQUE NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS attendances (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id),
                started_at TEXT NOT NULL,
                ended_at TEXT,
                duration_seconds REAL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'em_andamento',
                transcript_json TEXT NOT NULL DEFAULT '[]',
                analysis_json TEXT NOT NULL DEFAULT '{}',
                central_json TEXT NOT NULL DEFAULT '[]',
                sgd_text TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS knowledge_docs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                source_name TEXT NOT NULL DEFAULT 'Importação local',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id TEXT PRIMARY KEY,
                user_id TEXT,
                action TEXT NOT NULL,
                attendance_id TEXT,
                created_at TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS sgd_versions (
                id TEXT PRIMARY KEY,
                attendance_id TEXT NOT NULL REFERENCES attendances(id) ON DELETE CASCADE,
                user_id TEXT NOT NULL REFERENCES users(id),
                content TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT 'Edição',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_attendance_user_date
            ON attendances(user_id, created_at DESC);

            CREATE INDEX IF NOT EXISTS idx_audit_attendance
            ON audit_log(attendance_id, created_at);
            """
        )

        run_migrations(conn)

        # Remove sessões vencidas.
        conn.execute(
            "DELETE FROM web_sessions WHERE expires_at < ?",
            (utc_now(),),
        )

        # Criação ou atualização do administrador definido no .env.
        username = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
        password = os.getenv("ADMIN_PASSWORD", "")

        if password:
            existing = conn.execute(
                "SELECT id FROM users WHERE username = ?",
                (username,),
            ).fetchone()

            if existing:
                conn.execute(
                    "UPDATE users SET password_hash = ? WHERE username = ?",
                    (hash_password(password), username),
                )

                conn.execute(
                    "DELETE FROM web_sessions WHERE user_id = ?",
                    (existing["id"],),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO users(
                        id, username, password_hash, role, created_at
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        username,
                        hash_password(password),
                        "admin",
                        utc_now(),
                    ),
                )


# ============================================================
# SENHAS E CRIPTOGRAFIA
# ============================================================

def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)

    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        310_000,
    )

    return (
        f"pbkdf2_sha256$"
        f"{base64.b64encode(salt).decode()}$"
        f"{base64.b64encode(digest).decode()}"
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$", 2)

        if scheme != "pbkdf2_sha256":
            return False

        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)

        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            310_000,
        )

        return hmac.compare_digest(actual, expected)

    except Exception:
        return False


@functools.lru_cache(maxsize=1)
def get_fernet() -> Fernet:
    key_env = os.getenv("SETTINGS_ENCRYPTION_KEY")

    if key_env:
        try:
            return Fernet(key_env.encode())
        except Exception as exc:
            raise RuntimeError(
                "SETTINGS_ENCRYPTION_KEY inválida. "
                "Gere uma chave Fernet válida."
            ) from exc

    key_path = DATA_DIR / ".settings.key"

    if not key_path.exists():
        key_path.write_bytes(Fernet.generate_key())

        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass

    return Fernet(key_path.read_bytes().strip())


# ============================================================
# CONFIGURAÇÕES SALVAS
# ============================================================

# Cache em memória das configurações já descriptografadas.
# É invalidado em setting_set; evita consulta + descriptografia a cada requisição.
_settings_cache: dict[str, str] | None = None
_settings_lock = threading.Lock()


def _load_settings() -> dict[str, str]:
    global _settings_cache

    with _settings_lock:
        if _settings_cache is None:
            with db() as conn:
                rows = conn.execute(
                    "SELECT key, value FROM settings"
                ).fetchall()

            loaded: dict[str, str] = {}

            for row in rows:
                value = row["value"]

                if row["key"].endswith("_API_KEY") and value:
                    try:
                        value = get_fernet().decrypt(value.encode()).decode()
                    except (InvalidToken, ValueError):
                        value = ""

                loaded[row["key"]] = value

            _settings_cache = loaded

        return _settings_cache


def setting_get(key: str, default: str = "") -> str:
    value = _load_settings().get(key)
    return default if value is None else value


def setting_set(key: str, value: str) -> None:
    global _settings_cache

    if key.endswith("_API_KEY") and value:
        value = get_fernet().encrypt(value.encode()).decode()

    with db() as conn:
        conn.execute(
            """
            INSERT INTO settings(key, value)
            VALUES(?, ?)
            ON CONFLICT(key)
            DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )

    with _settings_lock:
        _settings_cache = None


def effective_setting(
    key: str,
    env_name: str,
    default: str = "",
) -> str:
    return os.getenv(env_name) or setting_get(key, default)


# ============================================================
# AUDITORIA
# ============================================================

def write_audit(
    user_id: str | None,
    action: str,
    attendance_id: str | None = None,
    detail: str = "",
) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT INTO audit_log(
                id, user_id, action, attendance_id, created_at, detail
            )
            VALUES(?,?,?,?,?,?)
            """,
            (
                str(uuid.uuid4()),
                user_id,
                action,
                attendance_id,
                utc_now(),
                detail[:1000],
            ),
        )


# ============================================================
# APLICAÇÃO FASTAPI
# ============================================================

http_client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global http_client

    init_db()
    get_fernet()

    # Cliente HTTP compartilhado: reaproveita conexões TLS com Groq/Gemini.
    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(180, connect=15),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    )

    try:
        yield
    finally:
        await http_client.aclose()
        http_client = None


def get_http_client() -> httpx.AsyncClient:
    if http_client is None:
        raise HTTPException(
            status_code=503,
            detail="Serviço ainda inicializando.",
        )

    return http_client


app = FastAPI(
    title="JDREL HUB — Suporte IA",
    version="0.2.0",
    lifespan=lifespan,
)

app.mount(
    "/static",
    StaticFiles(directory=BASE_DIR / "static"),
    name="static",
)

# ============================================================
# CABEÇALHOS DE SEGURANÇA
# ============================================================

@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

    response.headers["Permissions-Policy"] = (
        "camera=(), geolocation=(), "
        "microphone=(self), display-capture=(self)"
    )

    if APP_ENV == "production":
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )

    # Arquivos estáticos são servidos com ?v=<versão>; o HTML e a API, sem cache.
    path = request.url.path

    if path.startswith("/static/") and request.query_params.get("v"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path == "/" or path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"

    return response


# ============================================================
# AUTENTICAÇÃO
# ============================================================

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
                u.role,
                s.expires_at
            FROM web_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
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
        "role": row["role"],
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


# ============================================================
# FUNÇÕES DE ATENDIMENTO
# ============================================================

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


def attendance_dir(attendance_id: str) -> Path:
    path = STORAGE_DIR / attendance_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_suffix(filename: str, content_type: str) -> str:
    suffix = Path(filename or "").suffix.lower()

    if re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        return suffix

    guessed = mimetypes.guess_extension(content_type or "")

    return guessed or ".bin"


def safe_json(text_value: str, fallback: Any) -> Any:
    try:
        return json.loads(text_value)
    except (TypeError, json.JSONDecodeError):
        return fallback


# ============================================================
# ROTAS INICIAIS
# ============================================================

@functools.lru_cache(maxsize=1)
def _index_html(version_key: str) -> str:
    html = (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")

    for asset in ("styles.css", "app.js"):
        html = html.replace(
            f'"/static/{asset}"',
            f'"/static/{asset}?v={version_key}"',
        )

    return html


@app.get("/", response_class=HTMLResponse)
def index():
    static_dir = BASE_DIR / "static"

    # A versão muda quando qualquer arquivo do frontend muda (cache busting).
    version_key = format(
        max(
            (static_dir / name).stat().st_mtime_ns
            for name in ("index.html", "styles.css", "app.js")
        ),
        "x",
    )

    return HTMLResponse(_index_html(version_key))


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "service": "jdrel-suporte-ia",
        "version": app.version,
    }


# ============================================================
# LOGIN
# ============================================================

class LoginInput(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


LOGIN_MAX_FAILURES = 8
LOGIN_WINDOW_SECONDS = 15 * 60

_login_failures: dict[str, deque[float]] = defaultdict(deque)
_login_lock = threading.Lock()


def _login_keys(request: Request, username: str) -> list[str]:
    client_ip = request.client.host if request.client else "?"
    return [f"ip:{client_ip}", f"user:{username.lower()}"]


def _login_blocked(keys: list[str]) -> bool:
    cutoff = time.monotonic() - LOGIN_WINDOW_SECONDS

    with _login_lock:
        for key in keys:
            attempts = _login_failures[key]

            while attempts and attempts[0] < cutoff:
                attempts.popleft()

            if len(attempts) >= LOGIN_MAX_FAILURES:
                return True

    return False


def _login_register_failure(keys: list[str]) -> None:
    now = time.monotonic()

    with _login_lock:
        for key in keys:
            _login_failures[key].append(now)


def _login_reset(keys: list[str]) -> None:
    with _login_lock:
        for key in keys:
            _login_failures.pop(key, None)


# Rota síncrona: o FastAPI a executa em thread separada, então o PBKDF2
# (310 mil iterações) não trava o loop de eventos dos outros usuários.
@app.post("/api/login")
def login(payload: LoginInput, request: Request):
    username = payload.username.strip()
    keys = _login_keys(request, username)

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
            "SELECT * FROM users WHERE username = ?",
            (username,),
        ).fetchone()

    if not row or not verify_password(
        payload.password,
        row["password_hash"],
    ):
        _login_register_failure(keys)

        raise HTTPException(
            status_code=401,
            detail="Usuário ou senha inválidos.",
        )

    _login_reset(keys)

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

    response = JSONResponse(
        {
            "user": {
                "id": row["id"],
                "username": row["username"],
                "role": row["role"],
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

    write_audit(row["id"], "login")

    return response


@app.post("/api/logout")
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
            write_audit(row["user_id"], "logout")

    response = JSONResponse({"ok": True})
    response.delete_cookie("jdrel_session", path="/")

    return response


@app.get("/api/me")
def me(
    user: dict[str, str] = Depends(get_current_user),
):
    return {"user": user}


# ============================================================
# CRIAÇÃO E FINALIZAÇÃO DE ATENDIMENTOS
# ============================================================

@app.post("/api/attendances")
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


@app.post("/api/attendances/{attendance_id}/finish")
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


# ============================================================
# TRANSCRIÇÃO DE ÁUDIO — GROQ
# ============================================================

@app.post("/api/attendances/{attendance_id}/transcribe")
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

    await run_in_threadpool(attendance_row, attendance_id, user)

    data = await audio.read()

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

    suffix = safe_suffix(
        audio.filename or "audio.webm",
        audio.content_type or "audio/webm",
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
            detail = (
                "Falha na transcrição Groq: "
                + response.text[:700]
            )

            await run_in_threadpool(
                write_audit,
                user["id"],
                "transcription_error",
                attendance_id,
                detail,
            )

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
        return {
            "saved": True,
            "transcribed": False,
            "pending": True,
            "text": "",
            "message": (
                "Não foi possível acessar a Groq: "
                f"{str(exc)[:300]}. O trecho ficou salvo e será "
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


# ============================================================
# CAPTURA DE QUADROS DA TELA
# ============================================================

class FrameInput(BaseModel):
    second: float
    data_url: str


class FramesInput(BaseModel):
    frames: list[FrameInput] = Field(
        default_factory=list,
        max_length=16,
    )


@app.post("/api/attendances/{attendance_id}/frames")
def save_frames(
    attendance_id: str,
    payload: FramesInput,
    user: dict[str, str] = Depends(get_current_user),
):
    attendance_row(attendance_id, user)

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


# ============================================================
# UPLOAD DE GRAVAÇÕES (TELA E ÁUDIO COMPLETO)
# ============================================================

# Gravação completa de cada fonte de áudio (prévia), além da tela.
MEDIA_KINDS = {
    "screen_recording": "video/webm",
    "audio_cliente": "audio/webm",
    "audio_tecnico": "audio/webm",
}
AUDIO_MEDIA_KINDS = ("audio_cliente", "audio_tecnico")


def media_file(attendance_id: str, kind: str) -> Path | None:
    """Arquivo salvo de um tipo de mídia (ignora .part e .peaks.json)."""
    folder = STORAGE_DIR / attendance_id

    if not folder.is_dir():
        return None

    for candidate in sorted(folder.glob(f"{kind}.*")):
        if candidate.suffix not in {".part", ".json"}:
            return candidate

    return None


def media_summary(attendance_id: str) -> dict[str, Any]:
    """Informações das gravações salvas (áudio e tela), para a prévia no navegador."""
    summary: dict[str, Any] = {}

    screen = media_file(attendance_id, "screen_recording")

    if screen:
        meta_path = screen.with_name("screen_recording.meta.json")
        meta = safe_json(
            meta_path.read_text(encoding="utf-8") if meta_path.exists() else "",
            {},
        )

        summary["screen"] = {
            "url": f"/api/attendances/{attendance_id}/media/screen_recording",
            "bytes": screen.stat().st_size,
            "duration": meta.get("duration") if isinstance(meta, dict) else None,
        }

    for kind in AUDIO_MEDIA_KINDS:
        path = media_file(attendance_id, kind)

        if not path:
            continue

        peaks_path = path.with_name(f"{kind}.peaks.json")
        meta = safe_json(
            peaks_path.read_text(encoding="utf-8")
            if peaks_path.exists()
            else "",
            {},
        )

        summary[kind.removeprefix("audio_")] = {
            "url": f"/api/attendances/{attendance_id}/media/{kind}",
            "bytes": path.stat().st_size,
            "peaks": meta.get("peaks", []) if isinstance(meta, dict) else [],
            "duration": meta.get("duration") if isinstance(meta, dict) else None,
        }

    return summary


@app.post("/api/attendances/{attendance_id}/files/{kind}")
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

    attendance_row(attendance_id, user)

    folder = attendance_dir(attendance_id)

    # Remove versão anterior do mesmo tipo (ex.: extensão diferente).
    previous = media_file(attendance_id, kind)

    path = folder / (
        kind
        + safe_suffix(
            file.filename or "media.webm",
            file.content_type or MEDIA_KINDS[kind],
        )
    )

    # Grava em blocos de 1 MB: o vídeo nunca fica inteiro na memória.
    limit = MAX_VIDEO_MB * 1024 * 1024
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


@app.get("/api/attendances/{attendance_id}/media/{kind}")
def get_attendance_media(
    attendance_id: str,
    kind: str,
    user: dict[str, str] = Depends(get_current_user),
):
    if kind not in MEDIA_KINDS:
        raise HTTPException(status_code=404, detail="Mídia não encontrada.")

    attendance_row(attendance_id, user)

    path = media_file(attendance_id, kind)

    if not path:
        raise HTTPException(status_code=404, detail="Mídia não encontrada.")

    # FileResponse aceita requisições Range: o player consegue avançar/voltar.
    media_type = mimetypes.guess_type(path.name)[0] or MEDIA_KINDS[kind]

    if kind in AUDIO_MEDIA_KINDS:
        media_type = media_type.replace("video/", "audio/")

    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": "private, no-store"},
    )


# ============================================================
# MODELOS DE ENTRADA
# ============================================================

class AnalyzeInput(BaseModel):
    notes: str = Field(
        default="",
        max_length=8000,
    )


class GenerateInput(BaseModel):
    mode: str = Field(
        default="normal",
        pattern="^(normal|short|didactic)$",
    )

    notes: str = Field(
        default="",
        max_length=8000,
    )


class ValidateInput(BaseModel):
    sgd_text: str = Field(
        min_length=1,
        max_length=15000,
    )


# ============================================================
# BASE DE CONHECIMENTO
# ============================================================

STOPWORDS = {
    "a", "o", "as", "os", "de", "da", "do", "das", "dos",
    "e", "em", "no", "na", "nos", "nas", "um", "uma",
    "uns", "umas", "para", "por", "com", "sem", "que",
    "se", "ao", "aos", "foi", "ser", "ter", "tem",
    "tinha", "está", "esta", "estava", "cliente",
    "tecnico", "técnico", "sistema", "dominio",
    "domínio", "mais", "menos", "não", "sim", "como",
    "quando", "qual", "porque", "sobre", "durante",
    "após", "antes", "ele", "ela", "eles", "elas",
    "isso", "essa", "esse", "aqui", "ali", "vou",
    "pode", "pelo", "pela", "nosso", "nossa",
    "será", "estou", "estamos", "certo", "ok",
}


def search_tokens(query: str, max_tokens: int = 80) -> list[str]:
    """Palavras relevantes da consulta, sem stopwords, na ordem em que aparecem."""
    seen: dict[str, None] = {}

    for token in re.findall(r"[\wÀ-ÿ]{3,}", query.lower()):
        if token not in STOPWORDS and token not in seen:
            seen[token] = None

            if len(seen) >= max_tokens:
                break

    return list(seen)


def knowledge_candidates(
    query: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Artigos candidatos via SQLite FTS5 (ranking BM25).

    Completa com os artigos mais recentes quando há menos resultados
    que o limite, como na versão anterior.
    """
    tokens = search_tokens(query)

    ranked: list[tuple[float, sqlite3.Row]] = []

    with db() as conn:
        if tokens:
            match_expr = " OR ".join(
                '"' + token.replace('"', "") + '"'
                for token in tokens
            )

            ranked = [
                (-row["score"], row)
                for row in conn.execute(
                    """
                    SELECT d.id, d.title, substr(d.body, 1, 4000) AS body,
                           d.url, d.source_name, bm25(knowledge_fts) AS score
                    FROM knowledge_fts
                    JOIN knowledge_docs d ON d.rowid = knowledge_fts.rowid
                    WHERE knowledge_fts MATCH ?
                    ORDER BY score
                    LIMIT ?
                    """,
                    (match_expr, limit),
                ).fetchall()
            ]

        if len(ranked) < limit:
            found = {row["id"] for _, row in ranked}

            extra = conn.execute(
                """
                SELECT id, title, substr(body, 1, 4000) AS body,
                       url, source_name
                FROM knowledge_docs
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit + len(found),),
            ).fetchall()

            for row in extra:
                if row["id"] not in found and len(ranked) < limit:
                    ranked.append((0.0, row))

    max_score = max(
        (score for score, _ in ranked),
        default=1,
    ) or 1

    return [
        {
            "id": doc["id"],
            "title": doc["title"],
            "body": re.sub(
                r"\s+",
                " ",
                doc["body"],
            ).strip()[:1800],
            "url": doc["url"],
            "source": doc["source_name"],
            "lexical_score": round(
                max(0.0, score) / max_score,
                3,
            ),
        }
        for score, doc in ranked
    ]


# ============================================================
# TRANSCRIÇÃO EM TEXTO
# ============================================================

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


# ============================================================
# INTEGRAÇÃO COM GEMINI
# ============================================================

def gemini_model() -> str:
    return effective_setting(
        "GEMINI_MODEL",
        "GEMINI_MODEL",
        DEFAULT_GEMINI_MODEL,
    )


def _gemini_parts(
    prompt: str,
    image_paths: list[Path],
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = [
        {"text": prompt}
    ]

    for path in image_paths[:12]:
        try:
            data = path.read_bytes()
        except OSError:
            continue

        if len(data) > 2 * 1024 * 1024:
            continue

        mime = (
            "image/png"
            if path.suffix.lower() == ".png"
            else "image/jpeg"
        )

        time_match = re.search(
            r"_(\d+)s$",
            path.stem,
        )

        frame_second = (
            time_match.group(1)
            if time_match
            else "desconhecido"
        )

        parts.append(
            {
                "text": (
                    "Quadro da tela capturado aproximadamente "
                    f"no segundo {frame_second} do atendimento:"
                )
            }
        )

        parts.append(
            {
                "inlineData": {
                    "mimeType": mime,
                    "data": base64.b64encode(data).decode(),
                }
            }
        )

    return parts


async def gemini_call(
    prompt: str,
    image_paths: list[Path] | None = None,
    extra_parts: list[dict[str, Any]] | None = None,
) -> str:
    api_key = await run_in_threadpool(
        effective_setting,
        "GEMINI_API_KEY",
        "GEMINI_API_KEY",
    )

    if not api_key:
        raise HTTPException(
            status_code=503,
            detail=(
                "Configure a chave do Google Gemini "
                "nas configurações administrativas."
            ),
        )

    model = gemini_model()

    parts = await run_in_threadpool(
        _gemini_parts,
        prompt,
        image_paths or [],
    )

    if extra_parts:
        parts.extend(extra_parts)

    url = (
        "https://generativelanguage.googleapis.com/"
        f"v1beta/models/{model}:generateContent"
    )

    try:
        # A chave vai no cabeçalho, não na URL (URLs acabam em logs).
        # Sobrecarga temporária do Gemini (429/500/503): tenta de novo
        # após 2 s e 6 s antes de desistir.
        for delay in (2, 6, None):
            response = await get_http_client().post(
                url,
                headers={"x-goog-api-key": api_key},
                json={
                    "contents": [
                        {
                            "role": "user",
                            "parts": parts,
                        }
                    ],
                    "generationConfig": {
                        "temperature": 0.2,
                        "responseMimeType": "application/json",
                    },
                },
            )

            if response.status_code not in (429, 500, 503) or delay is None:
                break

            await asyncio.sleep(delay)

        if response.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Erro da API Gemini ({response.status_code}): "
                    f"{response.text[:700]}"
                ),
            )

        body = response.json()

        candidates = body.get("candidates") or []

        if not candidates:
            feedback = body.get(
                "promptFeedback",
                {},
            )

            raise HTTPException(
                status_code=502,
                detail=(
                    "O Gemini não retornou uma resposta válida. "
                    f"Detalhes: {str(feedback)[:500]}"
                ),
            )

        content = candidates[0].get("content") or {}
        response_parts = content.get("parts") or []

        result = "".join(
            part.get("text", "")
            for part in response_parts
            if isinstance(part, dict)
        )

        if not result.strip():
            raise HTTPException(
                status_code=502,
                detail="O Gemini retornou uma resposta vazia.",
            )

        return result

    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                "Falha ao acessar o Gemini: "
                f"{str(exc)[:300]}"
            ),
        )


def extract_json(
    text_value: str,
) -> dict[str, Any]:
    cleaned = text_value.strip()

    cleaned = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        cleaned,
        flags=re.I,
    )

    try:
        data = json.loads(cleaned)

        return (
            data
            if isinstance(data, dict)
            else {"resultado": data}
        )

    except json.JSONDecodeError:
        match = re.search(
            r"\{[\s\S]*\}",
            cleaned,
        )

        if match:
            try:
                data = json.loads(match.group(0))

                return (
                    data
                    if isinstance(data, dict)
                    else {"resultado": data}
                )

            except json.JSONDecodeError:
                pass

    return {
        "resposta_textual": text_value
    }


# ============================================================
# TRANSCRIÇÃO AO VIVO — GEMINI LIVE
# ============================================================

def gemini_live_setup(model: str) -> dict[str, Any]:
    return {
        "model": f"models/{model}",
        "generationConfig": {"responseModalities": ["TEXT"]},
        "inputAudioTranscription": {"languageCodes": ["pt-BR"]},
    }


def _utc_iso(delta_seconds: int) -> str:
    moment = datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)
    return moment.isoformat().replace("+00:00", "Z")


@app.post("/api/attendances/{attendance_id}/live-token")
async def create_live_token(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    """Token temporário (uso único) para o navegador abrir a sessão ao vivo.

    A chave do Gemini nunca sai do servidor; o token só permite iniciar
    uma sessão de transcrição com a configuração travada abaixo.
    """
    await run_in_threadpool(attendance_row, attendance_id, user)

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
        raise HTTPException(
            status_code=502,
            detail=f"Falha ao contatar o Gemini: {str(exc)[:300]}",
        )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=(
                f"O Gemini recusou a sessão ao vivo ({response.status_code}): "
                f"{response.text[:400]}"
            ),
        )

    token = (response.json() or {}).get("name", "")

    if not token:
        raise HTTPException(
            status_code=502,
            detail="O Gemini não retornou o token da sessão ao vivo.",
        )

    return {"token": token, "ws_url": GEMINI_LIVE_WS_URL, "setup": setup}


class LiveSegment(BaseModel):
    source: str = Field(pattern="^(cliente|tecnico)$")
    start: float = Field(ge=0, le=24 * 3600)
    end: float | None = Field(default=None, ge=0, le=24 * 3600)
    text: str = Field(min_length=1, max_length=5000)


class LiveSegmentsInput(BaseModel):
    segments: list[LiveSegment] = Field(default_factory=list, max_length=50)


@app.post("/api/attendances/{attendance_id}/live-segments")
def save_live_segments(
    attendance_id: str,
    payload: LiveSegmentsInput,
    user: dict[str, str] = Depends(get_current_user),
):
    attendance_row(attendance_id, user)

    segments = [
        segment.model_dump()
        for segment in payload.segments
        if segment.text.strip()
    ]

    if segments:
        with db() as conn:
            insert_segments(conn, attendance_id, segments)

    return {"saved": len(segments)}


# ============================================================
# TRANSCRIÇÃO DE RESERVA — GEMINI
# ============================================================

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


@app.post("/api/attendances/{attendance_id}/transcribe-pending")
async def transcribe_pending(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    await run_in_threadpool(attendance_row, attendance_id, user)

    result = await transcribe_pending_with_gemini(attendance_id, user["id"])

    return {
        "segments": await run_in_threadpool(load_segments, attendance_id),
        "chunks": result["chunks"],
        "error": result["error"],
        "pending": await run_in_threadpool(
            _pending_audio_count, attendance_id
        ),
    }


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
            raw = await gemini_call(prompt, extra_parts=parts)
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


# ============================================================
# ANÁLISE DO ATENDIMENTO
# ============================================================

@app.post("/api/attendances/{attendance_id}/analyze")
async def analyze_attendance(
    attendance_id: str,
    payload: AnalyzeInput,
    user: dict[str, str] = Depends(get_current_user),
):
    attendance = await run_in_threadpool(attendance_row, attendance_id, user)

    fallback = await transcribe_pending_with_gemini(
        attendance_id,
        user["id"],
    )

    segments = await run_in_threadpool(load_segments, attendance_id)

    transcript = transcript_as_text(segments)

    if not transcript and not payload.notes.strip():
        raise HTTPException(
            status_code=400,
            detail=(
                fallback["error"]
                or (
                    "Ainda não há transcrição. Configure a chave do "
                    "Gemini ou informe notas do atendimento."
                )
            ),
        )

    search_text = (
        transcript + "\n" + payload.notes
    )[:10000]

    # Base pequena: todos os artigos vão para o Gemini, que compara pelo
    # significado (não só por palavras iguais). Base grande: pré-filtro FTS.
    total_docs = await run_in_threadpool(knowledge_count)

    candidates = await run_in_threadpool(
        knowledge_candidates,
        search_text,
        limit=60 if total_docs <= 60 else 25,
    )

    # Artigos da Central que o técnico informou: entram primeiro.
    linked = await run_in_threadpool(
        linked_central_docs,
        _attendance_links(attendance),
    )
    linked_ids = {doc["id"] for doc in linked}
    candidates = linked + [
        doc for doc in candidates if doc["id"] not in linked_ids
    ]

    def _list_frames() -> list[Path]:
        folder = attendance_dir(attendance_id) / "frames"

        return (
            sorted(folder.glob("frame_*.jpg"))
            + sorted(folder.glob("frame_*.png"))
        )

    frames = await run_in_threadpool(_list_frames)

    prompt = f"""
Você é um assistente de documentação técnica de suporte.
Analise a transcrição e os quadros de tela anexados.

Responda SOMENTE com JSON válido em português usando as chaves:

problema,
modulo,
mensagens_erro (array),
evidencias_visuais (array),
verificacoes_e_acoes_observadas (array),
orientacoes_faladas (array),
resultado (use 'não confirmado' quando não houver evidência),
pendencias (array),
procedimentos_recomendados (array),
observacoes_de_confianca (array),
artigos_relevantes (array de objetos com id, justificativa e relevancia de 0 a 1).

REGRAS:
- Não invente telas, cliques, alterações, mensagens de erro ou resultados.
- Diferencie claramente o que foi dito do que é visível nas imagens.
- As imagens são quadros amostrados, não um vídeo contínuo.
- Se uma ação não estiver comprovada, escreva 'não confirmado'.
- Os artigos da base local abaixo são referências reais importadas.
- Não afirme que são da Central oficial se a origem não estiver indicada.
- Faça correspondência semântica pelo significado do problema.
- Selecione somente IDs de artigos que realmente ajudem.
- Artigos com "informado_pelo_tecnico": true foram usados no atendimento:
  inclua-os sempre em artigos_relevantes.
- Se nenhum artigo for compatível, retorne array vazio.
- Não crie IDs nem links.

TRANSCRIÇÃO SEPARADA POR FONTE:
{transcript or '(sem transcrição automática)'}

NOTAS ADICIONAIS DO TÉCNICO:
{payload.notes or '(nenhuma)'}

ARTIGOS CANDIDATOS DA BASE LOCAL:
{json.dumps(candidates, ensure_ascii=False)}
"""

    raw = await gemini_call(
        prompt,
        frames,
    )

    analysis = extract_json(raw)

    candidate_map = {
        item["id"]: item
        for item in candidates
    }

    selected_articles = []

    selected = (
        analysis.get("artigos_relevantes", [])
        if isinstance(analysis, dict)
        else []
    )

    if isinstance(selected, list):
        for choice in selected:
            if not isinstance(choice, dict):
                continue

            article_id = choice.get("id")

            if article_id not in candidate_map:
                continue

            article = dict(
                candidate_map[article_id]
            )

            try:
                relevance = float(
                    choice.get("relevancia", 0.5)
                )
            except (TypeError, ValueError):
                relevance = 0.5

            article["relevance"] = max(
                0.0,
                min(1.0, relevance),
            )

            article["match_reason"] = str(
                choice.get(
                    "justificativa",
                    "Correspondência contextual avaliada pelo Gemini",
                )
            )[:600]

            article["description"] = article.pop(
                "body",
                "",
            )[:450]

            selected_articles.append(article)

    def _persist_analysis() -> None:
        # Não utiliza fallback lexical como se fosse confirmação da IA.
        with db() as conn:
            conn.execute(
                """
                UPDATE attendances
                SET analysis_json = ?,
                    central_json = ?,
                    notes = ?
                WHERE id = ?
                """,
                (
                    json.dumps(
                        analysis,
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        selected_articles,
                        ensure_ascii=False,
                    ),
                    payload.notes,
                    attendance_id,
                ),
            )

        write_audit(
            user["id"],
            "ai_analysis",
            attendance_id,
            (
                "Gemini; quadros="
                + str(len(frames))
                + "; artigos="
                + str(len(selected_articles))
            ),
        )

    await run_in_threadpool(_persist_analysis)

    return {
        "analysis": analysis,
        "articles": selected_articles,
        "frames_used": min(len(frames), 12),
        "model": await run_in_threadpool(gemini_model),
        "segments": segments,
        "gemini_transcribed_chunks": fallback["chunks"],
        "transcription_warning": fallback["error"],
    }


# ============================================================
# GERAÇÃO DE SGD
# ============================================================

@app.post("/api/attendances/{attendance_id}/generate")
async def generate_sgd(
    attendance_id: str,
    payload: GenerateInput,
    user: dict[str, str] = Depends(get_current_user),
):
    row = await run_in_threadpool(attendance_row, attendance_id, user)
    segments = await run_in_threadpool(load_segments, attendance_id)

    analysis = safe_json(
        row["analysis_json"],
        {},
    )

    articles = safe_json(
        row["central_json"],
        [],
    )

    transcript = transcript_as_text(segments)

    linked = await run_in_threadpool(
        linked_central_docs,
        _attendance_links(row),
    )

    length_instruction = {
        "normal": (
            "Use tamanho moderado, objetivo e suficiente "
            "para o histórico técnico."
        ),
        "short": (
            "Produza a versão mais curta possível sem remover "
            "fatos técnicos essenciais."
        ),
        "didactic": (
            "Produza uma versão mais explicativa, com passos "
            "claros, mas sem redundância."
        ),
    }[payload.mode]

    prompt = f"""
Gere um registro para o SGD em português brasileiro,
linguagem técnica, profissional e objetiva.

Retorne SOMENTE JSON com as chaves 'modulo', 'assunto', 'duvida' e 'registro':

- 'modulo': nome curto do sistema/módulo tratado (ex.: Onvio, Folha,
  Escrita Fiscal, Contábil). Use 'Geral' se não for possível identificar.
- 'assunto': "<Módulo> - <dúvida resumida>", em uma linha de até 120
  caracteres, no estilo de título (ex.: "Onvio - Como preencher a
  planilha padrão de cadastro de usuários de cliente?").
- 'duvida': interpretação da dúvida do cliente, escrita em primeira pessoa
  como se fosse o cliente, em 1 ou 2 frases objetivas, pronta para colar
  no SGD (ex.: "Preciso de auxílio para saber como preencher a planilha
  padrão de cadastro de usuários de cliente."). Sem nomes ou dados pessoais.
- 'registro': o registro do procedimento, conforme abaixo.

O registro deve conter as seções:

PROBLEMA RELATADO:
ANÁLISE REALIZADA:
PROCEDIMENTO EXECUTADO:
RESULTADO:
ORIENTAÇÕES AO CLIENTE:

REGRAS OBRIGATÓRIAS:
- Não invente ações, configurações alteradas ou testes realizados.
- Não declare resolvido sem evidência explícita na transcrição,
  análise ou confirmação nas notas do técnico.
- Separe procedimentos executados pelo técnico de recomendações
  ainda não executadas.
- Se resultado não estiver confirmado, use
  'Resultado não confirmado durante o atendimento'.
- Não inclua artigos inexistentes.
- Artigos locais importados são referências, não prova de que foram seguidos.
- Artigos da Central INFORMADOS PELO TÉCNICO foram usados no atendimento.
  Quando houver um, ou quando a transcrição mostrar que o passo a passo de
  um artigo foi seguido, descreva o PROCEDIMENTO EXECUTADO com os nomes
  exatos de menus, botões e campos do artigo (ex.: "Controle > Permissões >
  Usuários"), sem incluir passos que a transcrição contradiga.
- Termine o registro com uma linha "Referência: <url>" para cada artigo
  informado pelo técnico.
- Não repita conversa informal.
- Não exponha dados pessoais desnecessários.
- {length_instruction}

TRANSCRIÇÃO:
{transcript or '(sem transcrição automática)'}

ANÁLISE CONTEXTUAL E VISUAL:
{json.dumps(analysis, ensure_ascii=False)}

ARTIGOS DA CENTRAL INFORMADOS PELO TÉCNICO (usados no atendimento):
{json.dumps(linked, ensure_ascii=False) if linked else '(nenhum)'}

ARTIGOS RELACIONADOS ENCONTRADOS NA BASE IMPORTADA:
{json.dumps(articles, ensure_ascii=False)}

NOTAS DO TÉCNICO:
{payload.notes or row['notes'] or '(nenhuma)'}
"""

    raw = await gemini_call(prompt)

    generated = extract_json(raw)

    register = str(
        generated.get("registro")
        or generated.get("resposta_textual")
        or raw
    ).strip()

    module = str(generated.get("modulo") or "").strip()[:60] or "Geral"
    subject = str(generated.get("assunto") or "").strip()[:200]
    question = str(generated.get("duvida") or "").strip()[:2000]

    def _persist_register() -> None:
        with db() as conn:
            conn.execute(
                """
                UPDATE attendances
                SET sgd_text = ?,
                    sgd_module = ?,
                    sgd_subject = ?,
                    sgd_question = ?
                WHERE id = ?
                """,
                (
                    register,
                    module,
                    subject,
                    question,
                    attendance_id,
                ),
            )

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
                    register,
                    f"Geração ({payload.mode})",
                    utc_now(),
                ),
            )

        write_audit(
            user["id"],
            "sgd_generated",
            attendance_id,
            f"mode={payload.mode}",
        )

    await run_in_threadpool(_persist_register)

    return {
        "registro": register,
        "modulo": module,
        "assunto": subject,
        "duvida": question,
        "model": await run_in_threadpool(gemini_model),
    }


# ============================================================
# VALIDAÇÃO DO SGD
# ============================================================

@app.post("/api/attendances/{attendance_id}/validate")
async def validate_sgd(
    attendance_id: str,
    payload: ValidateInput,
    user: dict[str, str] = Depends(get_current_user),
):
    row = await run_in_threadpool(attendance_row, attendance_id, user)
    segments = await run_in_threadpool(load_segments, attendance_id)

    articles = safe_json(
        row["central_json"],
        [],
    )

    prompt = f"""
Valide o registro SGD abaixo usando APENAS os artigos
de referência fornecidos e as evidências transcritas.

Retorne JSON com:
status ("coerente", "revisar" ou "sem_base_suficiente"),
pontos_coerentes (array),
pontos_sem_evidencia (array),
divergencias_dos_artigos (array),
recomendacao.

Não considere um procedimento recomendado como se tivesse sido executado.
Se não houver artigos relacionados, declare sem base suficiente.
Não finja validação da Central oficial.

REGISTRO SGD:
{payload.sgd_text}

ARTIGOS LOCAIS IMPORTADOS:
{json.dumps(articles, ensure_ascii=False)}

TRANSCRIÇÃO:
{transcript_as_text(segments)}
"""

    raw = await gemini_call(prompt)

    validation = extract_json(raw)

    await run_in_threadpool(
        write_audit,
        user["id"],
        "sgd_validated",
        attendance_id,
    )

    return {
        "validation": validation,
    }


# ============================================================
# LISTAGEM DE ATENDIMENTOS
# ============================================================

@app.get("/api/attendances")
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
                    u.username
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

    return {
        "items": [
            dict(row)
            for row in rows
        ]
    }


@app.get("/api/attendances/{attendance_id}")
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


# ============================================================
# VERSÕES DO SGD
# ============================================================

@app.get("/api/attendances/{attendance_id}/versions")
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


# ============================================================
# CONFIGURAÇÕES ADMINISTRATIVAS
# ============================================================

@app.get("/api/admin/settings")
def get_settings(
    user: dict[str, str] = Depends(require_admin),
):
    return {
        "groq_configured": bool(
            effective_setting(
                "GROQ_API_KEY",
                "GROQ_API_KEY",
            )
        ),
        "gemini_configured": bool(
            effective_setting(
                "GEMINI_API_KEY",
                "GEMINI_API_KEY",
            )
        ),
        "groq_model": effective_setting(
            "GROQ_MODEL",
            "GROQ_MODEL",
            DEFAULT_GROQ_MODEL,
        ),
        "gemini_model": effective_setting(
            "GEMINI_MODEL",
            "GEMINI_MODEL",
            DEFAULT_GEMINI_MODEL,
        ),
        "central_url": effective_setting(
            "CENTRAL_URL",
            "CENTRAL_URL",
            DEFAULT_CENTRAL_URL,
        ),
        "knowledge_count": knowledge_count(),
        "keys_source": (
            "variáveis de ambiente"
            if (
                os.getenv("GROQ_API_KEY")
                or os.getenv("GEMINI_API_KEY")
            )
            else "armazenamento criptografado local"
        ),
    }


def knowledge_count() -> int:
    with db() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs"
            ).fetchone()[0]
        )


def normalize_api_key(value: str) -> str:
    """Remove espaços, aspas e um eventual 'NOME_DA_VARIAVEL=' colado junto."""
    key = re.sub(r"\s+", "", value or "").strip("\"'")

    if "=" in key and re.match(r"^[A-Za-z_]+=", key):
        key = key.split("=", 1)[1].strip("\"'")

    return key


async def check_api_key(
    provider: str,
    api_key: str,
    model: str = "",
) -> tuple[str, str]:
    """Testa a chave. Retorna (status, mensagem): ok | invalid | warning."""
    key = normalize_api_key(api_key)

    if not key:
        return "invalid", "Nenhuma chave informada ou cadastrada."

    if provider == "groq":
        if key.startswith("xai-"):
            return "invalid", (
                "Esta é uma chave do Grok (xAI), não da Groq. Crie a chave "
                "em console.groq.com/keys: ela começa com gsk_."
            )

        url = "https://api.groq.com/openai/v1/models"
        headers = {"Authorization": f"Bearer {key}"}
        name = "a Groq"
    else:
        if key.startswith(("gsk_", "xai-")):
            return "invalid", (
                "Esta chave não é do Google Gemini. Crie a chave em "
                "aistudio.google.com/apikey."
            )

        model = model or gemini_model()
        url = (
            "https://generativelanguage.googleapis.com/"
            f"v1beta/models/{model}"
        )
        headers = {"x-goog-api-key": key}
        name = "o Gemini"

    try:
        response = await get_http_client().get(
            url,
            headers=headers,
            timeout=20,
        )
    except httpx.HTTPError as exc:
        return "warning", (
            f"Não foi possível contatar {name} para testar a chave "
            f"({str(exc)[:200]}). Verifique a internet do servidor."
        )

    code = response.status_code
    text_value = response.text[:400]

    if code < 400:
        if provider == "gemini":
            return "ok", f"Chave válida e modelo {model} disponível."
        return "ok", "Chave válida."

    if code in (401, 403) or "API_KEY_INVALID" in text_value:
        return "invalid", (
            f"{name[0].upper()}{name[1:]} recusou a chave (erro {code}). Confira se copiou "
            "a chave inteira ou gere uma nova."
        )

    if code == 404 and provider == "gemini":
        return "warning", (
            f"A chave parece válida, mas o modelo '{model}' não foi "
            "encontrado. Confira o nome do modelo Gemini."
        )

    if code == 429:
        return "ok", (
            "Chave válida, mas o limite de uso foi atingido agora. "
            "Aguarde alguns minutos."
        )

    return "warning", f"Resposta inesperada de {name} ({code}): {text_value}"


class KeyTestInput(BaseModel):
    provider: str = Field(pattern="^(groq|gemini)$")
    api_key: str = Field(default="", max_length=500)
    model: str = Field(default="", max_length=100)


@app.post("/api/admin/settings/test")
async def test_api_key(
    payload: KeyTestInput,
    user: dict[str, str] = Depends(require_admin),
):
    env_name = (
        "GROQ_API_KEY" if payload.provider == "groq" else "GEMINI_API_KEY"
    )

    key = payload.api_key.strip() or await run_in_threadpool(
        effective_setting,
        env_name,
        env_name,
    )

    status, message = await check_api_key(
        payload.provider,
        key,
        payload.model.strip(),
    )

    return {"status": status, "message": message}


class SettingsInput(BaseModel):
    groq_api_key: str = Field(
        default="",
        max_length=500,
    )

    gemini_api_key: str = Field(
        default="",
        max_length=500,
    )

    groq_model: str = Field(
        default=DEFAULT_GROQ_MODEL,
        max_length=100,
    )

    gemini_model: str = Field(
        default=DEFAULT_GEMINI_MODEL,
        max_length=100,
    )

    central_url: str = Field(
        default="",
        max_length=500,
    )


@app.post("/api/admin/settings")
async def save_settings(
    payload: SettingsInput,
    user: dict[str, str] = Depends(require_admin),
):
    if (
        payload.central_url.strip()
        and not payload.central_url.startswith("https://")
    ):
        raise HTTPException(
            status_code=400,
            detail="A URL da Central deve começar com https://",
        )

    groq_key = normalize_api_key(payload.groq_api_key)
    gemini_key = normalize_api_key(payload.gemini_api_key)
    checks: dict[str, str] = {}

    # Testa antes de salvar: chave recusada não é gravada.
    if groq_key:
        status, message = await check_api_key("groq", groq_key)

        if status == "invalid":
            raise HTTPException(status_code=400, detail=f"Groq: {message}")

        checks["groq"] = message

    if gemini_key:
        status, message = await check_api_key(
            "gemini",
            gemini_key,
            payload.gemini_model.strip() or DEFAULT_GEMINI_MODEL,
        )

        if status == "invalid":
            raise HTTPException(status_code=400, detail=f"Gemini: {message}")

        checks["gemini"] = message

    return await run_in_threadpool(
        _save_settings, payload, groq_key, gemini_key, checks, user
    )


def _save_settings(
    payload: SettingsInput,
    groq_key: str,
    gemini_key: str,
    checks: dict[str, str],
    user: dict[str, str],
) -> dict[str, Any]:
    if groq_key:
        setting_set("GROQ_API_KEY", groq_key)

    if gemini_key:
        setting_set("GEMINI_API_KEY", gemini_key)

    setting_set(
        "GROQ_MODEL",
        payload.groq_model.strip()
        or DEFAULT_GROQ_MODEL,
    )

    setting_set(
        "GEMINI_MODEL",
        payload.gemini_model.strip()
        or DEFAULT_GEMINI_MODEL,
    )

    if payload.central_url.strip():
        setting_set(
            "CENTRAL_URL",
            payload.central_url.strip(),
        )

    write_audit(
        user["id"],
        "admin_settings_updated",
    )

    return {**get_settings(user), "checks": checks}


# ============================================================
# IMPORTAÇÃO DA BASE DE CONHECIMENTO
# ============================================================

@app.post("/api/admin/knowledge/import")
def import_knowledge(
    file: UploadFile = File(...),
    admin: dict[str, str] = Depends(require_admin),
):
    name = (
        file.filename or "base.txt"
    ).lower()

    if not name.endswith(
        (".txt", ".md", ".json")
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Importe somente arquivos .txt, .md ou .json."
            ),
        )

    # Lê no máximo 5 MB + 1 byte, sem carregar arquivos maiores inteiros.
    data = file.file.read(5 * 1024 * 1024 + 1)

    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=(
                "O arquivo de conhecimento deve ter no máximo 5 MB."
            ),
        )

    text_value = data.decode(
        "utf-8-sig",
        errors="replace",
    )

    documents: list[dict[str, str]] = []

    if name.endswith(".json"):
        try:
            parsed = json.loads(text_value)

            if isinstance(parsed, dict):
                parsed = parsed.get(
                    "articles",
                    [parsed],
                )

            for item in (
                parsed
                if isinstance(parsed, list)
                else []
            ):
                if (
                    isinstance(item, dict)
                    and (
                        item.get("body")
                        or item.get("content")
                    )
                ):
                    documents.append(
                        {
                            "title": str(
                                item.get("title")
                                or item.get("name")
                                or "Artigo importado"
                            ),
                            "body": str(
                                item.get("body")
                                or item.get("content")
                            ),
                            "url": str(
                                item.get("url")
                                or item.get("link")
                                or ""
                            ),
                        }
                    )

        except json.JSONDecodeError:
            raise HTTPException(
                status_code=400,
                detail=(
                    "JSON inválido. Use uma lista de objetos "
                    "com title, body e url opcional."
                ),
            )

    else:
        headings = list(
            re.finditer(
                r"(?m)^#{1,3}\s+(.+?)\s*$",
                text_value,
            )
        )

        if headings:
            for idx, match in enumerate(headings):
                body_start = match.end()

                body_end = (
                    headings[idx + 1].start()
                    if idx + 1 < len(headings)
                    else len(text_value)
                )

                body = text_value[
                    body_start:body_end
                ].strip()

                if body:
                    documents.append(
                        {
                            "title": match.group(1).strip()[:200],
                            "body": body,
                            "url": "",
                        }
                    )

        elif text_value.strip():
            documents = [
                {
                    "title": Path(
                        file.filename or "Base importada"
                    ).stem,
                    "body": text_value.strip(),
                    "url": "",
                }
            ]

    if not documents:
        raise HTTPException(
            status_code=400,
            detail=(
                "Não encontrei artigos com conteúdo nesse arquivo."
            ),
        )

    with db() as conn:
        for item in documents:
            conn.execute(
                """
                INSERT INTO knowledge_docs(
                    id, title, body, url, source_name, created_at
                )
                VALUES(?,?,?,?,?,?)
                """,
                (
                    str(uuid.uuid4()),
                    item["title"][:200],
                    item["body"][:100000],
                    item["url"][:1000],
                    file.filename or "Importação",
                    utc_now(),
                ),
            )

    write_audit(
        admin["id"],
        "knowledge_imported",
        detail=(
            f"{len(documents)} artigos de {file.filename}"
        ),
    )

    return {
        "ok": True,
        "imported": len(documents),
        "total": knowledge_count(),
        "source": file.filename,
    }


# ============================================================
# CENTRAL DE SOLUÇÕES (LEITURA DE ARTIGOS POR LINK)
# ============================================================
# Os artigos da Central são páginas públicas no formato
# solucao.html?codigo=N. O servidor só aceita links desse host e monta a
# URL a partir do código (nunca busca uma URL arbitrária informada).

CENTRAL_HOST = "suporte.dominioatendimento.com"
CENTRAL_ARTICLE_URL = (
    f"https://{CENTRAL_HOST}/central/faces/solucao.html?codigo={{code}}"
)
CENTRAL_SOURCE_NAME = "Central de Soluções"


def central_codes(text_value: str, limit: int = 30) -> list[int]:
    """Códigos de artigos em links da Central (outros sites são ignorados)."""
    codes: list[int] = []

    for match in re.finditer(r"https?://[^\s<>\"']+", text_value or ""):
        link = match.group(0)
        host = re.sub(r"^https?://", "", link).split("/", 1)[0].lower()

        if host != CENTRAL_HOST:
            continue

        code = re.search(r"[?&]codigo=(\d{1,7})\b", link)

        if code and int(code.group(1)) not in codes:
            codes.append(int(code.group(1)))

        if len(codes) >= limit:
            break

    return codes


def central_url(code: int) -> str:
    return CENTRAL_ARTICLE_URL.format(code=int(code))


class _CentralArticleParser(HTMLParser):
    """Extrai o texto do bloco id="solucao" até "Soluções Relacionadas"."""

    BLOCK_TAGS = {
        "p", "div", "br", "li", "ul", "ol", "tr", "table",
        "h1", "h2", "h3", "h4", "h5", "h6", "section",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0          # profundidade dentro do bloco do artigo
        self.skip = 0           # dentro de <script>/<style>
        self.ended = False      # chegou em "Soluções Relacionadas"
        self.parts: list[str] = []
        self.related: list[int] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)

        if self.depth == 0:
            if tag == "div" and attributes.get("id") == "solucao":
                self.depth = 1
            return

        if tag in {"script", "style"}:
            self.skip += 1

        if tag not in {"br", "img", "input", "hr", "meta", "link"}:
            self.depth += 1

        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

        if self.ended and tag == "a":
            code = re.search(r"codigo=(\d{1,7})", attributes.get("href") or "")

            if code and int(code.group(1)) not in self.related:
                self.related.append(int(code.group(1)))

    def handle_endtag(self, tag: str) -> None:
        if self.depth == 0:
            return

        if tag in {"script", "style"} and self.skip:
            self.skip -= 1

        if tag not in {"br", "img", "input", "hr", "meta", "link"}:
            self.depth -= 1

        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self.depth == 0 or self.skip:
            return

        if "Soluções Relacionadas" in data:
            self.ended = True

        if not self.ended:
            self.parts.append(data)


def parse_central_article(page: str) -> dict[str, Any]:
    parser = _CentralArticleParser()
    parser.feed(page)

    lines = [
        re.sub(r"[ \t\u00a0]+", " ", line).strip()
        for line in "".join(parser.parts).splitlines()
    ]
    lines = [line for line in lines if line]

    # Remove o convite do vídeo, que não faz parte do passo a passo.
    lines = [
        line for line in lines
        if not re.match(r"(?i)^(assista ao vídeo|passo$|abaixo!?$)", line)
    ]

    title = lines[0][:200] if lines else ""
    body = "\n".join(lines[1:]).strip()

    return {"title": title, "body": body, "related": parser.related[:10]}


async def fetch_central_article(code: int) -> dict[str, Any]:
    url = central_url(code)

    try:
        response = await get_http_client().get(
            url,
            headers={"User-Agent": "JDREL-HUB (suporte interno)"},
            timeout=20,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Não foi possível acessar a Central: {str(exc)[:200]}",
        )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"A Central respondeu com erro {response.status_code}.",
        )

    article = parse_central_article(response.text)

    if len(article["body"]) < 80 or not article["title"]:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Artigo {code} não encontrado na Central "
                "ou o conteúdo exige login."
            ),
        )

    return {**article, "url": url, "code": code}


def upsert_central_doc(article: dict[str, Any]) -> str:
    """Grava (ou atualiza) o artigo na base local. Retorna o id."""
    with db() as conn:
        existing = conn.execute(
            "SELECT id FROM knowledge_docs WHERE url = ?",
            (article["url"],),
        ).fetchone()

        if existing:
            conn.execute(
                """
                UPDATE knowledge_docs
                SET title = ?, body = ?, source_name = ?, created_at = ?
                WHERE id = ?
                """,
                (
                    article["title"],
                    article["body"][:100000],
                    CENTRAL_SOURCE_NAME,
                    utc_now(),
                    existing["id"],
                ),
            )
            return str(existing["id"])

        doc_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO knowledge_docs(
                id, title, body, url, source_name, created_at
            )
            VALUES(?,?,?,?,?,?)
            """,
            (
                doc_id,
                article["title"],
                article["body"][:100000],
                article["url"],
                CENTRAL_SOURCE_NAME,
                utc_now(),
            ),
        )
        return doc_id


def linked_central_docs(
    links: list[str],
    body_chars: int = 6000,
) -> list[dict[str, Any]]:
    """Artigos que o técnico informou no atendimento, lidos da base local."""
    if not links:
        return []

    with db() as conn:
        rows = conn.execute(
            f"""
            SELECT id, title, body, url, source_name
            FROM knowledge_docs
            WHERE url IN ({",".join("?" * len(links))})
            """,
            links,
        ).fetchall()

    by_url = {row["url"]: row for row in rows}

    return [
        {
            "id": by_url[link]["id"],
            "title": by_url[link]["title"],
            "body": by_url[link]["body"][:body_chars],
            "url": link,
            "source": by_url[link]["source_name"],
            "informado_pelo_tecnico": True,
        }
        for link in links
        if link in by_url
    ]


class CentralLinksInput(BaseModel):
    urls: str = Field(min_length=10, max_length=20000)


@app.post("/api/admin/knowledge/central")
async def import_central_links(
    payload: CentralLinksInput,
    admin: dict[str, str] = Depends(require_admin),
):
    codes = central_codes(payload.urls, limit=30)

    if not codes:
        raise HTTPException(
            status_code=400,
            detail=(
                "Nenhum link válido da Central. Use links como "
                f"https://{CENTRAL_HOST}/central/faces/solucao.html?codigo=6111"
            ),
        )

    results = []

    for index, code in enumerate(codes):
        if index:
            await asyncio.sleep(1)  # uma página por vez, sem sobrecarregar a Central

        try:
            article = await fetch_central_article(code)
            await run_in_threadpool(upsert_central_doc, article)
            results.append(
                {"code": code, "ok": True, "title": article["title"], "url": article["url"]}
            )
        except HTTPException as exc:
            results.append(
                {"code": code, "ok": False, "error": str(exc.detail), "url": central_url(code)}
            )

    await run_in_threadpool(
        write_audit,
        admin["id"],
        "knowledge_central_imported",
        None,
        f"{sum(item['ok'] for item in results)}/{len(results)} artigos",
    )

    return {
        "results": results,
        "imported": sum(item["ok"] for item in results),
        "total": await run_in_threadpool(knowledge_count),
    }


def _attendance_links(row: sqlite3.Row) -> list[str]:
    links = safe_json(row["central_links"], [])
    return [str(link) for link in links if isinstance(link, str)]


def _save_attendance_links(attendance_id: str, links: list[str]) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE attendances SET central_links = ? WHERE id = ?",
            (json.dumps(links), attendance_id),
        )


def _links_summary(links: list[str]) -> list[dict[str, str]]:
    docs = {doc["url"]: doc for doc in linked_central_docs(links, body_chars=0)}
    return [
        {"url": link, "title": docs[link]["title"] if link in docs else link}
        for link in links
    ]


@app.post("/api/attendances/{attendance_id}/central-links")
async def add_central_links(
    attendance_id: str,
    payload: CentralLinksInput,
    user: dict[str, str] = Depends(get_current_user),
):
    row = await run_in_threadpool(attendance_row, attendance_id, user)
    codes = central_codes(payload.urls, limit=5)

    if not codes:
        raise HTTPException(
            status_code=400,
            detail=(
                "Cole um link de artigo da Central de Soluções "
                f"({CENTRAL_HOST}/central/faces/solucao.html?codigo=...)."
            ),
        )

    links = _attendance_links(row)
    errors = []

    for code in codes:
        try:
            article = await fetch_central_article(code)
        except HTTPException as exc:
            errors.append(str(exc.detail))
            continue

        await run_in_threadpool(upsert_central_doc, article)

        if article["url"] not in links:
            links.append(article["url"])

    links = links[:10]
    await run_in_threadpool(_save_attendance_links, attendance_id, links)

    return {
        "links": await run_in_threadpool(_links_summary, links),
        "errors": errors,
        "total": await run_in_threadpool(knowledge_count),
    }


@app.delete("/api/attendances/{attendance_id}/central-links")
def remove_central_link(
    attendance_id: str,
    url: str,
    user: dict[str, str] = Depends(get_current_user),
):
    row = attendance_row(attendance_id, user)
    links = [link for link in _attendance_links(row) if link != url]
    _save_attendance_links(attendance_id, links)
    return {"links": _links_summary(links)}


class KnowledgeArticleInput(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=20, max_length=100000)
    url: str = Field(default="", max_length=1000)


@app.post("/api/admin/knowledge/add")
def add_knowledge_article(
    payload: KnowledgeArticleInput,
    admin: dict[str, str] = Depends(require_admin),
):
    url = payload.url.strip()

    if url and not url.startswith(("https://", "http://")):
        raise HTTPException(
            status_code=400,
            detail="O link do artigo deve começar com https://",
        )

    doc_id = str(uuid.uuid4())

    with db() as conn:
        conn.execute(
            """
            INSERT INTO knowledge_docs(
                id, title, body, url, source_name, created_at
            )
            VALUES(?,?,?,?,?,?)
            """,
            (
                doc_id,
                payload.title.strip(),
                payload.body.strip(),
                url,
                "Central de Soluções (cadastro manual)",
                utc_now(),
            ),
        )

    write_audit(
        admin["id"],
        "knowledge_added",
        detail=payload.title.strip()[:200],
    )

    return {"ok": True, "id": doc_id, "total": knowledge_count()}


# ============================================================
# USUÁRIOS ADMINISTRATIVOS
# ============================================================

@app.get("/api/admin/users")
def list_users(
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT id, username, role, created_at
            FROM users
            ORDER BY created_at
            """
        ).fetchall()

    return {
        "items": [
            dict(row)
            for row in rows
        ]
    }


class UserInput(BaseModel):
    username: str = Field(
        min_length=1,
        max_length=80,
    )

    password: str = Field(
        min_length=10,
        max_length=256,
    )

    role: str = Field(
        default="tecnico",
        pattern="^(tecnico|admin)$",
    )


@app.post("/api/admin/users/create")
def create_user_json(
    payload: UserInput,
    admin: dict[str, str] = Depends(require_admin),
):
    username = payload.username.strip()

    if not username:
        raise HTTPException(
            status_code=400,
            detail="Informe um nome de usuário válido.",
        )

    try:
        with db() as conn:
            conn.execute(
                """
                INSERT INTO users(
                    id, username, password_hash, role, created_at
                )
                VALUES(?,?,?,?,?)
                """,
                (
                    str(uuid.uuid4()),
                    username,
                    hash_password(payload.password),
                    payload.role,
                    utc_now(),
                ),
            )

    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Este usuário já existe.",
        )

    write_audit(
        admin["id"],
        "user_created",
        detail=f"{username}:{payload.role}",
    )

    return {
        "ok": True,
        "username": username,
        "role": payload.role,
    }


# ============================================================
# BASE DE CONHECIMENTO — CONSULTA
# ============================================================

@app.get("/api/knowledge")
def list_public_knowledge(
    user: dict[str, str] = Depends(get_current_user),
):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT id, title, url, source_name, created_at
            FROM knowledge_docs
            ORDER BY created_at DESC
            LIMIT 100
            """
        ).fetchall()

    return {
        "items": [
            dict(row)
            for row in rows
        ]
    }


@app.get("/api/admin/knowledge")
def list_knowledge(
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT id, title, url, source_name, created_at
            FROM knowledge_docs
            ORDER BY created_at DESC
            LIMIT 100
            """
        ).fetchall()

    return {
        "items": [
            dict(row)
            for row in rows
        ]
    }


@app.delete("/api/admin/knowledge/{doc_id}")
def delete_knowledge(
    doc_id: str,
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        result = conn.execute(
            "DELETE FROM knowledge_docs WHERE id = ?",
            (doc_id,),
        )

    if result.rowcount == 0:
        raise HTTPException(
            status_code=404,
            detail="Artigo não encontrado.",
        )

    write_audit(
        admin["id"],
        "knowledge_deleted",
        detail=doc_id,
    )

    return {"ok": True}


# ============================================================
# SALVAR E EDITAR SGD
# ============================================================

class SgdSaveInput(BaseModel):
    sgd_text: str = Field(
        max_length=15000,
    )


@app.put("/api/attendances/{attendance_id}/sgd")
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


class SgdSummaryInput(BaseModel):
    module: str = Field(default="", max_length=60)
    subject: str = Field(default="", max_length=200)
    question: str = Field(default="", max_length=2000)


@app.put("/api/attendances/{attendance_id}/sgd-summary")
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


# ============================================================
# STATUS DAS INTEGRAÇÕES
# ============================================================

@app.get("/api/status")
def integration_status(
    user: dict[str, str] = Depends(get_current_user),
):
    return {
        "groq_configured": bool(
            effective_setting(
                "GROQ_API_KEY",
                "GROQ_API_KEY",
            )
        ),
        "gemini_configured": bool(
            effective_setting(
                "GEMINI_API_KEY",
                "GEMINI_API_KEY",
            )
        ),
        "knowledge_count": knowledge_count(),
        "max_video_mb": MAX_VIDEO_MB,
    }


# ============================================================
# TRATAMENTO DE ERROS HTTP
# ============================================================

@app.exception_handler(HTTPException)
async def http_exception_handler(
    request: Request,
    exc: HTTPException,
):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
        },
    )
