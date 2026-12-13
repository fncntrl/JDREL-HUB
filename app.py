
from __future__ import annotations

import base64
import collections
import contextvars
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
import functools
import hashlib
import hmac
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import asyncio
import sqlite3
import threading
import unicodedata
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
# Modelos reserva, usados quando o configurado está sobrecarregado ou sem
# cota (ordem de preferência). Pode ser trocado por GEMINI_FALLBACK_MODELS.
DEFAULT_GEMINI_FALLBACKS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3-flash-preview",
)
# Tempo máximo esperando um modelo antes de passar para o próximo.
GEMINI_CALL_TIMEOUT = float(os.getenv("GEMINI_CALL_TIMEOUT", "75"))
# Nível de raciocínio da análise, do SGD e da validação ("low" é mais rápido).
AI_THINKING_LEVEL = os.getenv("AI_THINKING_LEVEL", "low").strip().lower() or None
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


# Logs aparecem no terminal do uvicorn.
log = logging.getLogger("uvicorn.error")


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


def _migration_6_user_admin(conn: sqlite3.Connection) -> None:
    """Nome, situação (ativo), último acesso e filas de atendimento dos usuários."""
    conn.execute(
        "ALTER TABLE users ADD COLUMN full_name TEXT NOT NULL DEFAULT ''"
    )
    conn.execute(
        "ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1"
    )
    conn.execute("ALTER TABLE users ADD COLUMN last_seen_at TEXT")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS queues (
            id TEXT PRIMARY KEY,
            name TEXT UNIQUE NOT NULL COLLATE NOCASE,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_queues (
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            queue_id TEXT NOT NULL REFERENCES queues(id) ON DELETE CASCADE,
            PRIMARY KEY (user_id, queue_id)
        );
        """
    )


def _migration_7_profiles(conn: sqlite3.Connection) -> None:
    """Perfis de usuário personalizados; cada perfil tem um nível de acesso."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS profiles (
            id TEXT PRIMARY KEY,
            name TEXT UNIQUE NOT NULL COLLATE NOCASE,
            access TEXT NOT NULL CHECK (access IN ('admin', 'tecnico')),
            builtin INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """
    )
    now = utc_now()
    conn.executemany(
        "INSERT OR IGNORE INTO profiles(id, name, access, builtin, created_at) "
        "VALUES (?, ?, ?, 1, ?)",
        [
            ("tecnico", "Técnico", "tecnico", now),
            ("admin", "Administrador", "admin", now),
        ],
    )
    # users.role continua guardando o nível de acesso (admin/tecnico);
    # profile_id guarda o perfil escolhido, que pode ser personalizado.
    conn.execute("ALTER TABLE users ADD COLUMN profile_id TEXT")
    conn.execute("UPDATE users SET profile_id = role")


def _migration_8_central_live(conn: sqlite3.Connection) -> None:
    """Artigos da Central encontrados durante o atendimento (prévia sem IA)."""
    conn.execute(
        "ALTER TABLE attendances ADD COLUMN central_live_json "
        "TEXT NOT NULL DEFAULT '[]'"
    )


def _migration_9_knowledge_modules(conn: sqlite3.Connection) -> None:
    """Módulo da Central de cada artigo + progresso das importações de módulo."""
    conn.execute("ALTER TABLE knowledge_docs ADD COLUMN module TEXT")
    conn.execute("ALTER TABLE knowledge_docs ADD COLUMN module_id INTEGER")
    conn.execute("ALTER TABLE knowledge_docs ADD COLUMN code INTEGER")
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_knowledge_module
            ON knowledge_docs(module_id);

        CREATE TABLE IF NOT EXISTS central_module_imports (
            module_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            total INTEGER NOT NULL DEFAULT 0,
            imported INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'idle',
            error TEXT NOT NULL DEFAULT '',
            started_at TEXT,
            finished_at TEXT
        );
        """
    )

    for row in conn.execute("SELECT rowid, url FROM knowledge_docs").fetchall():
        found = re.search(r"[?&]codigo=(\d{1,7})\b", row[1] or "")

        if found:
            conn.execute(
                "UPDATE knowledge_docs SET code = ? WHERE rowid = ?",
                (int(found.group(1)), row[0]),
            )


MIGRATIONS = [
    _migration_1_transcript_segments,
    _migration_2_knowledge_fts,
    _migration_3_audio_chunks,
    _migration_4_sgd_summary,
    _migration_5_central_links,
    _migration_6_user_admin,
    _migration_7_profiles,
    _migration_8_central_live,
    _migration_9_knowledge_modules,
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
                    # O administrador do .env sempre volta ativo: é o acesso de recuperação.
                    "UPDATE users SET password_hash = ?, role = 'admin', active = 1, "
                    "profile_id = CASE WHEN profile_id IN "
                    "(SELECT id FROM profiles WHERE access = 'admin') "
                    "THEN profile_id ELSE 'admin' END "
                    "WHERE username = ?",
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
                        id, username, password_hash, role, profile_id, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        username,
                        hash_password(password),
                        "admin",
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

    if not row or not row["active"] or not verify_password(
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

        profile = conn.execute(
            "SELECT name FROM profiles WHERE id = ?",
            (row["profile_id"],),
        ).fetchone()

    response = JSONResponse(
        {
            "user": {
                "id": row["id"],
                "username": row["username"],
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
            presence_clear(row["user_id"])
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
# PRESENÇA (ONLINE / OFFLINE)
# ============================================================
# Cada aba aberta envia um sinal a cada 25 s. Ao fechar a aba, o navegador
# avisa a saída; se o aviso se perder (queda, PC desligado), a aba deixa de
# contar como online depois de PRESENCE_TIMEOUT segundos sem sinal.

PRESENCE_TIMEOUT = 90
_presence: dict[str, dict[str, float]] = {}
_presence_saved: dict[str, float] = {}
_presence_lock = threading.Lock()


def presence_clear(user_id: str) -> None:
    with _presence_lock:
        _presence.pop(user_id, None)


def presence_online(user_id: str) -> bool:
    limit = time.monotonic() - PRESENCE_TIMEOUT

    with _presence_lock:
        tabs = _presence.get(user_id, {})

        for tab_id in [t for t, seen in tabs.items() if seen < limit]:
            tabs.pop(tab_id, None)

        return bool(tabs)


class PresenceInput(BaseModel):
    tab_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    online: bool = True


@app.post("/api/presence")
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

    # Gera também o registro SGD na mesma chamada ao Gemini.
    with_sgd: bool = False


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
    thinking: str | None = None,
    label: str = "gemini",
    timeout: float = GEMINI_CALL_TIMEOUT,
    max_models: int | None = None,
) -> str:
    """Chama o Gemini. Se o modelo configurado estiver sobrecarregado (503),
    sem cota (429), indisponível ou demorar mais que `timeout`, tenta os
    modelos reserva em sequência. thinking ("low", "medium") limita o
    raciocínio interno do modelo."""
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

    parts = await run_in_threadpool(
        _gemini_parts,
        prompt,
        image_paths or [],
    )

    if extra_parts:
        parts.extend(extra_parts)

    chain = gemini_model_chain()[:max_models] if max_models else gemini_model_chain()
    failures: list[str] = []
    started = time.monotonic()

    for index, model in enumerate(chain):
        last = index == len(chain) - 1
        attempt_started = time.monotonic()

        try:
            result = await _gemini_request(
                api_key,
                model,
                parts,
                thinking,
                # O último modelo da fila recebe mais tempo antes de desistir.
                timeout * 2 if last else timeout,
            )
        except _GeminiRetryable as exc:
            failures.append(f"{model}: {exc}")
            log.warning(
                "Gemini %s: %s falhou em %.1f s (%s); %s",
                label,
                model,
                time.monotonic() - attempt_started,
                exc,
                "sem mais modelos" if last else "tentando o próximo modelo",
            )
            continue

        _gemini_used_model.set(model)
        log.info(
            "Gemini %s: %s respondeu em %.1f s (thinking=%s)",
            label,
            model,
            time.monotonic() - started,
            thinking or "padrão",
        )
        return result

    raise HTTPException(
        status_code=503,
        detail=(
            "O Gemini está sobrecarregado no momento e nenhum dos modelos "
            "respondeu. Tente novamente em alguns instantes. "
            f"({'; '.join(failures)[:600]})"
        ),
    )


class _GeminiRetryable(Exception):
    """Falha passageira ou do modelo: vale tentar outro modelo."""


# Modelo que efetivamente respondeu à última chamada desta requisição.
_gemini_used_model: contextvars.ContextVar[str] = contextvars.ContextVar(
    "gemini_used_model",
    default="",
)

# Modelos que recusaram thinkingConfig: não envia de novo para eles.
_thinking_unsupported: set[str] = set()


def gemini_model_chain() -> list[str]:
    """Modelo configurado primeiro; depois os reserva, sem repetir."""
    configured = gemini_model()
    reserves = [
        name.strip()
        for name in os.getenv(
            "GEMINI_FALLBACK_MODELS",
            ",".join(DEFAULT_GEMINI_FALLBACKS),
        ).split(",")
        if name.strip()
    ]

    return list(dict.fromkeys([configured, *reserves]))


async def _gemini_request(
    api_key: str,
    model: str,
    parts: list[dict[str, Any]],
    thinking: str | None,
    timeout: float,
) -> str:
    url = (
        "https://generativelanguage.googleapis.com/"
        f"v1beta/models/{model}:generateContent"
    )
    generation_config: dict[str, Any] = {
        "temperature": 0.2,
        "responseMimeType": "application/json",
    }

    if thinking and model not in _thinking_unsupported:
        generation_config["thinkingConfig"] = {"thinkingLevel": thinking}

    # Uma nova tentativa rápida no mesmo modelo para picos de 1-2 s;
    # depois disso, o próximo modelo da fila.
    for delay in (1.5, None):
        try:
            # A chave vai no cabeçalho, não na URL (URLs acabam em logs).
            response = await get_http_client().post(
                url,
                headers={"x-goog-api-key": api_key},
                json={
                    "contents": [{"role": "user", "parts": parts}],
                    "generationConfig": generation_config,
                },
                timeout=timeout,
            )
        except httpx.TimeoutException:
            raise _GeminiRetryable(f"sem resposta em {timeout:.0f} s")
        except httpx.HTTPError as exc:
            raise _GeminiRetryable(f"falha de conexão: {str(exc)[:120]}")

        # Modelo que não aceita o nível de raciocínio: repete sem ele.
        if (
            response.status_code == 400
            and "thinkingConfig" in generation_config
            and "thinking" in response.text.lower()
        ):
            _thinking_unsupported.add(model)
            generation_config.pop("thinkingConfig")
            continue

        if response.status_code in (429, 500, 502, 503, 504) and delay:
            await asyncio.sleep(delay)
            continue

        break

    status = response.status_code

    if status in (429, 500, 502, 503, 504, 404):
        # Sobrecarga, cota esgotada ou modelo inexistente para esta chave.
        raise _GeminiRetryable(f"HTTP {status}")

    if status >= 400:
        # Chave inválida, pedido malformado etc.: outro modelo não resolve.
        raise HTTPException(
            status_code=502,
            detail=f"Erro da API Gemini ({status}): {response.text[:700]}",
        )

    body = response.json()
    candidates = body.get("candidates") or []

    if not candidates:
        feedback = body.get("promptFeedback", {})
        raise HTTPException(
            status_code=502,
            detail=(
                "O Gemini não retornou uma resposta válida. "
                f"Detalhes: {str(feedback)[:500]}"
            ),
        )

    content = candidates[0].get("content") or {}
    result = "".join(
        part.get("text", "")
        for part in content.get("parts") or []
        if isinstance(part, dict)
    )

    if not result.strip():
        raise _GeminiRetryable("resposta vazia")

    return result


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
            raw = await gemini_call(prompt, extra_parts=parts, label="transcrição")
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
    # Busca automática na Central de Soluções (artigos oficiais).
    central_terms: list[str] = []
    central_found: list[dict[str, Any]] = []
    central_warning = ""

    if await run_in_threadpool(central_auto_search_enabled):
        central_terms, central_found, central_warning = await central_candidates(
            transcript,
            payload.notes,
            safe_json(attendance["central_live_json"], []),
        )

    # Ordem: informados pelo técnico, Central, base local (sem repetir).
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()

    for doc in [*linked, *central_found, *candidates]:
        url = doc.get("url") or ""

        if doc["id"] in seen_ids or (url and url in seen_urls):
            continue

        seen_ids.add(doc["id"])

        if url:
            seen_urls.add(url)

        merged.append(doc)

    candidates = merged[:40]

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
- Os artigos abaixo são referências reais. Os que têm
  "origem": "Central de Soluções" são artigos oficiais encontrados pela
  pesquisa automática na Central: selecione o(s) que corresponde(m) ao
  problema relatado e ao que foi feito no atendimento.
- Não afirme que um artigo é da Central oficial se a origem não estiver indicada.
- Faça correspondência semântica pelo significado do problema.
- Prefira 1 a 3 artigos realmente compatíveis a uma lista longa.
- Selecione somente IDs de artigos que realmente ajudem.
- Artigos com "informado_pelo_tecnico": true foram usados no atendimento:
  inclua-os sempre em artigos_relevantes.
- Se nenhum artigo for compatível, retorne array vazio.
- Não crie IDs nem links.

TRANSCRIÇÃO SEPARADA POR FONTE:
{transcript or '(sem transcrição automática)'}

NOTAS ADICIONAIS DO TÉCNICO:
{payload.notes or '(nenhuma)'}

ARTIGOS CANDIDATOS (CENTRAL DE SOLUÇÕES E BASE LOCAL):
{json.dumps(candidates, ensure_ascii=False)}
"""

    if payload.with_sgd:
        # Uma chamada só: análise + registro SGD.
        prompt += f"""

ALÉM DAS CHAVES ACIMA, inclua no mesmo JSON a chave "sgd": um objeto com
as chaves 'modulo', 'assunto', 'duvida' e 'registro', seguindo as regras
abaixo. Para o registro, os "ARTIGOS OFICIAIS DA CENTRAL CORRESPONDENTES"
são os artigos que você selecionou em artigos_relevantes com relevância
de 0.6 ou mais (use o texto deles na lista de candidatos acima).

--- REGRAS DO OBJETO "sgd" ---
{sgd_instructions(LENGTH_INSTRUCTIONS["normal"])}
--- FIM DAS REGRAS DO OBJETO "sgd" ---

IMPORTANTE: responda com UM único JSON contendo as chaves da análise e a
chave "sgd". Onde as regras acima dizem "Retorne SOMENTE JSON com as chaves
'modulo', 'assunto', 'duvida' e 'registro'", isso descreve o conteúdo do
objeto "sgd".
"""

    raw = await gemini_call(
        prompt,
        frames,
        thinking=AI_THINKING_LEVEL,
        label="análise + SGD" if payload.with_sgd else "análise",
    )

    analysis = extract_json(raw)
    sgd_data = analysis.pop("sgd", None) if isinstance(analysis, dict) else None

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

    sgd_result = None
    sgd_error = ""

    if payload.with_sgd:
        if isinstance(sgd_data, dict) and sgd_data.get("registro"):
            try:
                sgd_result = await run_in_threadpool(
                    save_generated_sgd,
                    attendance_id,
                    user,
                    sgd_data,
                    "Geração automática ao encerrar",
                    "mode=auto",
                )
            except HTTPException as exc:
                sgd_error = str(exc.detail)
        else:
            sgd_error = "A análise não trouxe o registro SGD; clique em Gerar registro SGD."

    return {
        "sgd": sgd_result,
        "sgd_error": sgd_error,
        "analysis": analysis,
        "articles": selected_articles,
        "frames_used": min(len(frames), 12),
        "model": _gemini_used_model.get() or await run_in_threadpool(gemini_model),
        "segments": segments,
        "gemini_transcribed_chunks": fallback["chunks"],
        "transcription_warning": fallback["error"],
        "central_terms": central_terms,
        "central_found": len(central_found),
        "central_warning": central_warning,
    }


# ============================================================
# GERAÇÃO DE SGD
# ============================================================

LENGTH_INSTRUCTIONS = {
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
}


def sgd_instructions(length_instruction: str) -> str:
    """Regras do registro SGD (usadas na geração e na análise combinada)."""
    return f"""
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
- ARTIGOS OFICIAIS DA CENTRAL CORRESPONDENTES trazem o passo a passo
  oficial do problema. Use-os assim:
  * No PROCEDIMENTO EXECUTADO, descreva o que o técnico fez usando os nomes
    exatos de menus, botões e campos do artigo, mas SOMENTE os passos que a
    transcrição, a tela ou as notas confirmam que foram feitos.
  * Passos do artigo que não foram feitos no atendimento vão em
    ORIENTAÇÕES AO CLIENTE (como orientação), nunca como executados.
  * Se o atendimento não tiver relação real com o artigo, ignore-o.
- Termine o registro com uma linha "Referência: <url>" para cada artigo
  informado pelo técnico e para o artigo oficial da Central efetivamente
  usado como base (no máximo 2 referências).
- Não repita conversa informal.
- Não exponha dados pessoais desnecessários.
- {length_instruction}

"""


def save_generated_sgd(
    attendance_id: str,
    user: dict[str, str],
    generated: Any,
    version_label: str,
    audit_detail: str,
) -> dict[str, str]:
    """Grava o SGD gerado (texto, módulo, assunto, dúvida e versão)."""
    raw = generated if isinstance(generated, str) else ""
    data = extract_json(generated) if isinstance(generated, str) else generated
    data = data if isinstance(data, dict) else {}

    register = str(
        data.get("registro")
        or data.get("resposta_textual")
        or raw
    ).strip()
    module = str(data.get("modulo") or "").strip()[:60] or "Geral"
    subject = str(data.get("assunto") or "").strip()[:200]
    question = str(data.get("duvida") or "").strip()[:2000]

    if not register:
        raise HTTPException(
            status_code=502,
            detail="O Gemini não devolveu o texto do registro SGD.",
        )

    with db() as conn:
        conn.execute(
            """
            UPDATE attendances
            SET sgd_text = ?, sgd_module = ?, sgd_subject = ?, sgd_question = ?
            WHERE id = ?
            """,
            (register, module, subject, question, attendance_id),
        )
        conn.execute(
            """
            INSERT INTO sgd_versions(
                id, attendance_id, user_id, content, label, created_at
            )
            VALUES(?,?,?,?,?,?)
            """,
            (
                str(uuid.uuid4()),
                attendance_id,
                user["id"],
                register,
                version_label,
                utc_now(),
            ),
        )

    write_audit(user["id"], "sgd_generated", attendance_id, audit_detail)

    return {
        "registro": register,
        "modulo": module,
        "assunto": subject,
        "duvida": question,
    }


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

    # Passo a passo completo dos artigos que a análise apontou como
    # correspondentes (até 2), para o SGD usar os nomes exatos de menus.
    def _relevance(item: dict[str, Any]) -> float:
        try:
            return float(item.get("relevance", 0))
        except (TypeError, ValueError):
            return 0.0

    linked_ids = {doc["id"] for doc in linked}
    matching = sorted(
        (
            item for item in articles
            if isinstance(item, dict)
            and item.get("id") not in linked_ids
            and _relevance(item) >= 0.6
        ),
        key=_relevance,
        reverse=True,
    )[:2]
    full_docs = await run_in_threadpool(
        knowledge_docs_by_ids,
        [item["id"] for item in matching],
    )
    official = [
        {
            "title": full_docs[item["id"]]["title"],
            "url": full_docs[item["id"]]["url"],
            "relevancia": _relevance(item),
            "por_que_corresponde": item.get("match_reason", ""),
            "passo_a_passo": full_docs[item["id"]]["body"][:6000],
        }
        for item in matching
        if item["id"] in full_docs
    ]

    if (
        not official
        and not linked
        and not articles
        and await run_in_threadpool(central_auto_search_enabled)
    ):
        # Sem análise (ex.: o Gemini falhou nela): procura na Central pelas
        # palavras-chave da transcrição e oferece os 2 primeiros artigos.
        terms = local_central_terms(f"{transcript}\n{payload.notes or row['notes']}")
        found, _ = await search_and_store(terms[:2], per_term=3)
        official = [
            {
                "title": article["title"],
                "url": article["url"],
                "relevancia": "não avaliada (busca por palavras-chave)",
                "por_que_corresponde": (
                    "Encontrado pela busca automática por palavras-chave. "
                    "Use SOMENTE se corresponder ao problema do atendimento."
                ),
                "passo_a_passo": article["body"][:6000],
            }
            for article in found[:2]
        ]

    length_instruction = LENGTH_INSTRUCTIONS[payload.mode]

    prompt = sgd_instructions(length_instruction) + f"""
TRANSCRIÇÃO:
{transcript or '(sem transcrição automática)'}

ANÁLISE CONTEXTUAL E VISUAL:
{json.dumps(analysis, ensure_ascii=False)}

ARTIGOS DA CENTRAL INFORMADOS PELO TÉCNICO (usados no atendimento):
{json.dumps(linked, ensure_ascii=False) if linked else '(nenhum)'}

ARTIGOS OFICIAIS DA CENTRAL CORRESPONDENTES AO ATENDIMENTO:
{json.dumps(official, ensure_ascii=False) if official else '(nenhum)'}

OUTROS ARTIGOS RELACIONADOS (resumo):
{json.dumps(articles, ensure_ascii=False)}

NOTAS DO TÉCNICO:
{payload.notes or row['notes'] or '(nenhuma)'}
"""

    raw = await gemini_call(prompt, thinking=AI_THINKING_LEVEL, label="geração SGD")

    saved = await run_in_threadpool(
        save_generated_sgd,
        attendance_id,
        user,
        raw,
        f"Geração ({payload.mode})",
        f"mode={payload.mode}",
    )
    register, module, subject, question = (
        saved["registro"], saved["modulo"], saved["assunto"], saved["duvida"]
    )

    return {
        "registro": register,
        "modulo": module,
        "assunto": subject,
        "duvida": question,
        "model": _gemini_used_model.get() or await run_in_threadpool(gemini_model),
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

    raw = await gemini_call(prompt, thinking=AI_THINKING_LEVEL, label="validação")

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


@app.delete("/api/attendances/{attendance_id}")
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


class BulkDeleteInput(BaseModel):
    # Lista de ids, ou all=True para apagar todos os que o usuário pode ver.
    ids: list[str] = Field(default_factory=list, max_length=1000)
    all: bool = False
    # Atendimentos que não devem ser apagados (ex.: o que está sendo gravado).
    exclude_ids: list[str] = Field(default_factory=list, max_length=20)


@app.post("/api/attendances/bulk-delete")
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
        "central_auto_search": central_auto_search_enabled(),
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

    # None mantém o valor atual (compatível com clientes antigos).
    central_auto_search: bool | None = None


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

    if payload.central_auto_search is not None:
        setting_set(
            "CENTRAL_AUTO_SEARCH",
            "1" if payload.central_auto_search else "0",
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

# Módulos da Central de Soluções (id usado no filtro da busca → nome).
CENTRAL_MODULES: dict[int, str] = {
    14: "Utilitários",
    13: "Folha",
    2: "Escrita",
    1: "Contabilidade",
    23: "Portal do Cliente",
    28: "Domínio Processos",
    29: "Domínio Messenger",
    41: "Contabilidade Digital",
    30: "Conta Digital",
    42: "Domínio Benefícios",
    44: "Domínio Cobranças",
    46: "Busca Convenções",
    25: "Área Técnica",
    3: "Honorários",
    26: "Importação Padrão",
    24: "Domínio Custos",
    27: "Portal do Empregado",
    5: "Patrimônio",
    12: "Processos",
    4: "Atualizar",
    8: "LALUR",
    10: "Registro",
    7: "Administrar",
    6: "Protocolo",
    9: "Auditoria",
    18: "Conteúdo",
    22: "Kolossus Auditor",
    19: "Busca NF-e",
    21: "Backup",
    17: "Geral",
}
# Módulos destacados no painel (os demais ficam em "Outros módulos").
CENTRAL_FEATURED_MODULES = [14, 13, 2, 1, 23, 28, 29]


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


def _upsert_central_doc(conn: sqlite3.Connection, article: dict[str, Any]) -> str:
    module = article.get("module") or None
    module_id = article.get("module_id")
    code = article.get("code")
    existing = conn.execute(
        "SELECT id FROM knowledge_docs WHERE url = ?",
        (article["url"],),
    ).fetchone()

    if existing:
        # Mantém o módulo já conhecido quando a origem não informa
        # (ex.: artigo lido direto pela página da solução).
        conn.execute(
            """
            UPDATE knowledge_docs
            SET title = ?, body = ?, source_name = ?, created_at = ?,
                module = COALESCE(?, module),
                module_id = COALESCE(?, module_id),
                code = COALESCE(?, code)
            WHERE id = ?
            """,
            (
                article["title"],
                article["body"][:100000],
                CENTRAL_SOURCE_NAME,
                utc_now(),
                module,
                module_id,
                code,
                existing["id"],
            ),
        )
        return str(existing["id"])

    doc_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO knowledge_docs(
            id, title, body, url, source_name, created_at,
            module, module_id, code
        )
        VALUES(?,?,?,?,?,?,?,?,?)
        """,
        (
            doc_id,
            article["title"],
            article["body"][:100000],
            article["url"],
            CENTRAL_SOURCE_NAME,
            utc_now(),
            module,
            module_id,
            code,
        ),
    )
    return doc_id


def upsert_central_doc(article: dict[str, Any]) -> str:
    """Grava (ou atualiza) o artigo na base local. Retorna o id."""
    with db() as conn:
        return _upsert_central_doc(conn, article)


def upsert_central_docs(articles: list[dict[str, Any]]) -> int:
    """Grava uma página inteira de artigos numa única transação."""
    with db() as conn:
        for article in articles:
            _upsert_central_doc(conn, article)

    return len(articles)


# ------------------------------------------------------------
# Busca automática na Central (mesma pesquisa da caixa
# "Qual sua dúvida?" do site). Os resultados já trazem o texto
# completo de cada solução.
# ------------------------------------------------------------

CENTRAL_SEARCH_URL = f"https://{CENTRAL_HOST}/central/faces/JSFInvoke.html"
CENTRAL_SEARCH_TTL = 3600
_central_search_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def central_auto_search_enabled() -> bool:
    return setting_get("CENTRAL_AUTO_SEARCH", "1") != "0"


def _first(value: Any) -> Any:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _plain_text(value: Any) -> str:
    parts = value if isinstance(value, list) else [value]
    text_value = " ".join(str(part) for part in parts if part)
    text_value = re.sub(r"<[^>]+>", " ", text_value)
    return re.sub(r"\s+", " ", html.unescape(text_value)).strip()


def parse_central_search(payload: str) -> list[dict[str, Any]]:
    """Converte a resposta XML/JSON (formato Solr) em artigos."""
    return parse_central_response(payload)[0]


def parse_central_response(payload: str) -> tuple[list[dict[str, Any]], int]:
    """Artigos da resposta + total de resultados (numFound)."""
    match = re.search(r"<value>(.*)</value>", payload, re.S)

    if not match:
        raise ValueError(payload.strip()[:200] or "resposta vazia")

    raw = match.group(1).strip()

    if raw.startswith("<![CDATA["):
        raw = raw[9:]
        raw = raw[:-3] if raw.endswith("]]>") else raw
    else:
        raw = html.unescape(raw)

    data = json.loads(raw)
    response_data = data.get("response") or {}
    docs = response_data.get("docs") or []
    total = int(response_data.get("numFound") or 0)
    articles = []

    for doc in docs:
        code = _first(doc.get("idSolucaoIntSGD"))

        if code is None:
            found = re.match(r"#(\d+)", str(doc.get("id", "")))
            code = found.group(1) if found else None

        try:
            code = int(code)
        except (TypeError, ValueError):
            continue

        title = _plain_text(_first(doc.get("titulo")))
        body = _plain_text(doc.get("descricaoSolucao"))

        if not title or len(body) < 40:
            continue

        module_raw = _plain_text(_first(doc.get("moduloSolucaoDescricao")))
        module_match = re.match(r"^\[(\d+)\]\s*", module_raw)
        module = module_raw[module_match.end():] if module_match else module_raw
        module_id = int(module_match.group(1)) if module_match else None

        if module_id is None:
            try:
                module_id = int(_first(doc.get("moduloSolucao")))
            except (TypeError, ValueError):
                module_id = None

        if module_id in CENTRAL_MODULES and not module:
            module = CENTRAL_MODULES[module_id]

        articles.append(
            {
                "code": code,
                "title": title,
                "body": body,
                "summary": _plain_text(doc.get("resumo"))[:1200],
                "module": module,
                "module_id": module_id,
                "topic": _plain_text(_first(doc.get("descricaoSolucaoTopicoSGD"))),
                "url": central_url(code),
            }
        )

    return articles, total


async def central_request(
    params: dict[str, Any],
    timeout: float = 15,
) -> tuple[list[dict[str, Any]], int]:
    """Chama a pesquisa da Central. Erros sobem como RuntimeError."""
    try:
        response = await get_http_client().post(
            CENTRAL_SEARCH_URL,
            data={
                "valueEL": "centralSolucoes.getSolucoes",
                "value": json.dumps(params, ensure_ascii=False),
            },
            headers={
                "User-Agent": "JDREL-HUB (suporte interno)",
                "Referer": (
                    f"https://{CENTRAL_HOST}/central/faces/"
                    "central-solucoes-resultados.html"
                ),
            },
            timeout=timeout,
        )
        response.raise_for_status()
        return parse_central_response(response.text)
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError(f"Central de Soluções indisponível: {str(exc)[:160]}") from exc


async def search_central(term: str, rows: int = 8) -> list[dict[str, Any]]:
    """Pesquisa na Central. Erros sobem como RuntimeError (quem chama trata)."""
    term = " ".join(term.split())[:150]

    if len(term) < 3:
        return []

    key = f"{term.lower()}|{rows}"
    cached = _central_search_cache.get(key)

    if cached and time.monotonic() - cached[0] < CENTRAL_SEARCH_TTL:
        return cached[1]

    params = {
        "palavraChave": term,
        "numeroPagina": "1",
        "linhasPorPagina": rows,
        "modulosSolucoes": "",
        "topicosTelefonia": "",
        "idTelaContabil": "",
        "isBuscarModuloGeral": True,
        "codigoSolucoesVinculadaMensagemErro": "",
        "areaTecnica": "false",
        "origem": "0",
        "visivelEm": "1,2",
    }

    articles, _total = await central_request(params)

    if len(_central_search_cache) > 500:
        _central_search_cache.clear()

    _central_search_cache[key] = (time.monotonic(), articles)

    return articles


async def central_search_terms(transcript: str, notes: str) -> list[str]:
    """Pede ao Gemini até 3 termos curtos para pesquisar na Central."""
    prompt = f"""
Você ajuda técnicos de suporte do sistema contábil Domínio (Thomson Reuters),
incluindo Onvio, Folha, Escrita Fiscal, Contabilidade e afins.

Leia o atendimento abaixo e crie até 3 termos de pesquisa para encontrar,
na Central de Soluções, o artigo que resolve o problema do cliente.

Regras:
- Cada termo deve ter de 2 a 8 palavras, no vocabulário do sistema
  (ex.: "vincular usuário onvio", "rescisão complementar folha",
  "erro ao gerar SPED fiscal").
- Se uma mensagem de erro foi dita ou lida, use um trecho dela como termo.
- O primeiro termo é o mais provável. Não repita termos.
- Responda SOMENTE com JSON: {{"termos": ["...", "..."]}}

TRANSCRIÇÃO:
{transcript[:8000] or '(sem transcrição)'}

NOTAS DO TÉCNICO:
{notes[:2000] or '(nenhuma)'}
"""

    data = extract_json(
        await gemini_call(
            prompt,
            thinking="low",
            label="termos da Central",
            timeout=25,
            max_models=2,
        )
    )
    terms = data.get("termos", []) if isinstance(data, dict) else []
    clean: list[str] = []

    for term in terms if isinstance(terms, list) else []:
        term = " ".join(str(term).split())[:150]

        if len(term) >= 3 and term.lower() not in {t.lower() for t in clean}:
            clean.append(term)

    return clean[:3]


async def central_candidates(
    transcript: str,
    notes: str,
    live_items: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[dict[str, Any]], str]:
    """Termos usados, artigos da Central (já gravados na base) e aviso.

    Os termos vêm do Gemini; se ele não responder a tempo, vêm das
    palavras-chave da própria transcrição (sem IA). Os artigos achados
    durante o atendimento (prévia) também entram."""
    warning = ""

    try:
        terms = await central_search_terms(transcript, notes)
    except Exception as exc:  # Gemini sobrecarregado ou resposta inesperada
        detail = getattr(exc, "detail", None) or str(exc)
        log.warning("Termos da Central pelo Gemini falharam: %s", str(detail)[:200])
        terms = []

    if not terms:
        terms = local_central_terms(f"{transcript}\n{notes}")

    started = time.monotonic()
    found, search_warning = await search_and_store(terms)
    warning = search_warning or warning

    log.info(
        "Central: %d termo(s), %d artigo(s) em %.1f s %s",
        len(terms),
        len(found),
        time.monotonic() - started,
        terms,
    )

    candidates = [
        {
            "id": article["doc_id"],
            "title": article["title"],
            "body": article["body"][:2500],
            "url": article["url"],
            "source": CENTRAL_SOURCE_NAME,
            "module": article["module"],
            "origem": "Central de Soluções",
        }
        for article in found[:15]
    ]

    # Artigos que apareceram na prévia durante o atendimento.
    known = {item["id"] for item in candidates}
    live_ids = [
        item["id"] for item in (live_items or [])[:8]
        if isinstance(item, dict) and item.get("id") and item["id"] not in known
    ]
    live_docs = await run_in_threadpool(knowledge_docs_by_ids, live_ids)

    for doc_id in live_ids:
        doc = live_docs.get(doc_id)

        if doc:
            candidates.append(
                {
                    "id": doc["id"],
                    "title": doc["title"],
                    "body": doc["body"][:2500],
                    "url": doc["url"],
                    "source": CENTRAL_SOURCE_NAME,
                    "origem": "Central de Soluções (encontrado durante o atendimento)",
                }
            )

    return terms, candidates, warning


def knowledge_docs_by_ids(ids: list[str]) -> dict[str, sqlite3.Row]:
    if not ids:
        return {}

    with db() as conn:
        rows = conn.execute(
            f"SELECT id, title, body, url, source_name FROM knowledge_docs "
            f"WHERE id IN ({','.join('?' * len(ids))})",
            ids,
        ).fetchall()

    return {row["id"]: row for row in rows}


# ------------------------------------------------------------
# Termos de busca SEM IA: vocabulário do sistema Domínio encontrado na
# transcrição + verbos de ação + trechos de mensagens de erro. Usado durante
# o atendimento (prévia) e quando o Gemini não responde.
# ------------------------------------------------------------

CENTRAL_PHRASES = [
    "agente de comunicação", "rescisão complementar", "folha complementar",
    "férias coletivas", "cfop", "cst", "inventário", "bloco k",
    "onvio processos", "onvio", "portal do cliente",
    "domínio web", "domínio atendimento", "folha de pagamento", "rescisão",
    "férias", "décimo terceiro", "13º salário", "esocial", "fgts digital",
    "fgts", "inss", "irrf", "dctfweb", "efd reinf", "reinf", "dirf", "gfip",
    "sped fiscal", "sped contribuições", "sped contábil", "ecd", "ecf",
    "escrita fiscal", "nota fiscal", "nfe", "nfse", "nfc-e", "cte",
    "importação", "importação padrão", "contabilidade", "lalur", "patrimônio",
    "honorários", "simples nacional", "pgdas", "defis", "das", "apuração",
    "balancete", "dre", "conciliação", "lançamentos", "plano de contas",
    "centro de custo", "certificado digital", "backup", "atualização",
    "banco de dados", "servidor", "licença", "permissões", "usuário gerente",
    "usuário", "senha", "empresa", "cadastro", "relatório", "guia",
    "pró-labore", "adiantamento", "admissão", "afastamento", "ponto",
    "integração contábil", "messenger", "kit", "auditoria",
]

CENTRAL_ACTIONS = [
    "vincular", "desvincular", "cadastrar", "registrar", "gerar", "calcular",
    "recalcular", "importar", "exportar", "enviar", "transmitir", "emitir",
    "excluir", "estornar", "configurar", "iniciar", "reiniciar", "parar",
    "instalar", "atualizar", "restaurar", "integrar", "conectar", "acessar",
    "liberar", "bloquear", "alterar", "corrigir", "imprimir", "fechar",
    "reabrir", "validar",
]

_STOPWORDS = set(
    """a o os as um uma uns umas de do da dos das no na nos nas em por para
    pra pro com sem que se e é ou mas mais menos muito pouco já ainda não sim
    eu tu ele ela nós vocês eles elas me te lhe isso isto aquilo esse essa
    este esta aqui ali lá então tá ta né aí ah oi olá bom boa dia tarde noite
    obrigado obrigada certo ok beleza vou vai vamos foi ser está estava tem
    tinha ter fazer faz fiz deu dá pode posso consegue consigo quando onde
    como qual quais porque porquê agora depois antes também só sobre até
    pessoal cliente técnico gente coisa tudo nada algum alguma meu minha seu
    sua nosso nossa ver vê olha olhar clicar clica aparece aparecendo você
    voce otimo ótimo bem tudo legal perfeito entendi entendo certinho
    favor exemplo dizer falar falou""".split()
)


def _fold(text_value: str) -> str:
    """Minúsculas e sem acentos, para comparar termos."""
    text_value = unicodedata.normalize("NFD", text_value.lower())
    return "".join(ch for ch in text_value if unicodedata.category(ch) != "Mn")


def local_central_terms(text_value: str, limit: int = 3) -> list[str]:
    folded = _fold(text_value or "")

    if len(folded.strip()) < 10:
        return []

    def count(phrase: str) -> int:
        return len(re.findall(r"\b" + re.escape(_fold(phrase)) + r"\b", folded))

    phrases = sorted(
        ((count(p), p) for p in CENTRAL_PHRASES),
        key=lambda item: -item[0],
    )
    phrases = [p for n, p in phrases if n]

    # Não usa uma frase que já está contida em outra encontrada
    # (ex.: "onvio" quando "onvio processos" já entrou).
    distinct: list[str] = []

    for phrase in phrases:
        if not any(_fold(phrase) in _fold(other) for other in distinct):
            distinct.append(phrase)

    actions = sorted(
        ((count(a), a) for a in CENTRAL_ACTIONS),
        key=lambda item: -item[0],
    )
    actions = [a for n, a in actions if n]

    terms: list[str] = []

    # 1) Trecho de mensagem de erro dita ou lida (o que vem depois de
    #    "mensagem/aviso"; só depois o que vem depois de "erro").
    for pattern in (
        r"(?:mensagem|aviso|alerta)\s*(?:de erro)?\s*(?:dizendo|que diz|:)?\s*[\"'“]?([^.!?\"”\n]{8,90})",
        r"\berro\s*(?::|dizendo|que diz)\s*[\"'“]?([^.!?\"”\n]{8,90})",
    ):
        match = re.search(pattern, text_value or "", re.I)

        if match:
            words = match.group(1).split()[:8]

            if len(words) >= 3:
                terms.append(" ".join(words))
                break

    # 2) Assunto principal + ação mais citada; 3) segundo assunto.
    if distinct:
        main = distinct[0]
        terms.append(f"{actions[0]} {main}" if actions else main)

        if len(distinct) > 1:
            second = distinct[1]
            terms.append(f"{main} {second}")

    # 4) Sem vocabulário conhecido: palavras mais frequentes.
    if not terms:
        words = [
            w for w in re.findall(r"[a-z0-9]{4,}", folded)
            if w not in _STOPWORDS
        ]
        common = [w for w, _ in collections.Counter(words).most_common(4)]

        if len(common) >= 3:
            terms.append(" ".join(common))

    unique: list[str] = []

    for term in terms:
        if _fold(term) not in {_fold(t) for t in unique}:
            unique.append(term)

    return unique[:limit]


async def search_and_store(terms: list[str], per_term: int = 8) -> tuple[list[dict[str, Any]], str]:
    """Pesquisa os termos na Central e grava os artigos na base local."""
    found: dict[int, dict[str, Any]] = {}
    warning = ""

    for term in terms:
        try:
            results = await search_central(term, rows=per_term)
        except RuntimeError as exc:
            warning = str(exc)
            continue

        for position, article in enumerate(results):
            entry = found.setdefault(article["code"], {**article, "hits": 0, "rank": position})
            entry["hits"] += 1
            entry["rank"] = min(entry["rank"], position)

        await asyncio.sleep(0.3)  # gentileza com o servidor da Central

    ordered = sorted(found.values(), key=lambda a: (-a["hits"], a["rank"]))

    for article in ordered:
        article["doc_id"] = await run_in_threadpool(upsert_central_doc, article)

    return ordered, warning


_central_live_last: dict[str, float] = {}


@app.post("/api/attendances/{attendance_id}/central-live")
async def central_live_search(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    """Prévia durante o atendimento: busca na Central pelas palavras-chave da
    transcrição até agora, sem usar o Gemini. Guarda o que encontrar para a
    análise final."""
    row = await run_in_threadpool(attendance_row, attendance_id, user)

    if not await run_in_threadpool(central_auto_search_enabled):
        return {"enabled": False, "terms": [], "articles": []}

    previous = safe_json(row["central_live_json"], [])

    # No máximo uma busca a cada 40 s por atendimento.
    now = time.monotonic()

    if now - _central_live_last.get(attendance_id, 0) < 40:
        return {"enabled": True, "terms": [], "articles": previous[:6], "skipped": True}

    _central_live_last[attendance_id] = now

    segments = await run_in_threadpool(load_segments, attendance_id)
    text_value = " ".join(seg.get("text", "") for seg in segments)[-8000:]
    terms = local_central_terms(text_value)

    if not terms:
        return {"enabled": True, "terms": [], "articles": previous[:6]}

    found, warning = await search_and_store(terms, per_term=5)

    merged: dict[int, dict[str, Any]] = {item["code"]: item for item in previous if isinstance(item, dict) and "code" in item}

    for article in found:
        entry = merged.setdefault(
            article["code"],
            {
                "code": article["code"],
                "id": article["doc_id"],
                "title": article["title"],
                "url": article["url"],
                "module": article["module"],
                "hits": 0,
            },
        )
        entry["hits"] += article["hits"]

    items = sorted(merged.values(), key=lambda a: -a["hits"])[:20]

    def _save() -> None:
        with db() as conn:
            conn.execute(
                "UPDATE attendances SET central_live_json = ? WHERE id = ?",
                (json.dumps(items, ensure_ascii=False), attendance_id),
            )

    await run_in_threadpool(_save)
    log.info("Central (prévia, sem IA): %s -> %d artigo(s)", terms, len(found))

    return {"enabled": True, "terms": terms, "articles": items[:6], "warning": warning}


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
            SELECT
                u.id, u.username, u.full_name, u.role, u.active,
                u.created_at, u.last_seen_at, u.profile_id,
                COALESCE(p.name, CASE u.role WHEN 'admin'
                    THEN 'Administrador' ELSE 'Técnico' END) AS profile_name,
                (SELECT COUNT(*) FROM attendances a WHERE a.user_id = u.id)
                    AS attendance_count
            FROM users u
            LEFT JOIN profiles p ON p.id = u.profile_id
            ORDER BY u.active DESC, u.role, u.username COLLATE NOCASE
            """
        ).fetchall()

        links = conn.execute(
            """
            SELECT uq.user_id, q.id, q.name
            FROM user_queues uq
            JOIN queues q ON q.id = uq.queue_id
            ORDER BY q.name COLLATE NOCASE
            """
        ).fetchall()

    queues_by_user: dict[str, list[dict[str, str]]] = defaultdict(list)

    for link in links:
        queues_by_user[link["user_id"]].append(
            {"id": link["id"], "name": link["name"]}
        )

    items = []

    for row in rows:
        item = dict(row)
        item["active"] = bool(item["active"])
        item["online"] = item["active"] and presence_online(row["id"])
        item["queues"] = queues_by_user.get(row["id"], [])
        item["is_me"] = row["id"] == admin["id"]
        items.append(item)

    return {
        "items": items,
        "online_count": sum(1 for item in items if item["online"]),
        "presence_timeout": PRESENCE_TIMEOUT,
    }


def _valid_queue_ids(conn: sqlite3.Connection, queue_ids: list[str]) -> list[str]:
    unique = list(dict.fromkeys(queue_ids))

    if not unique:
        return []

    marks = ",".join("?" for _ in unique)
    found = {
        row["id"]
        for row in conn.execute(
            f"SELECT id FROM queues WHERE id IN ({marks})",
            unique,
        )
    }

    missing = [queue_id for queue_id in unique if queue_id not in found]

    if missing:
        raise HTTPException(
            status_code=400,
            detail="Uma das filas escolhidas não existe mais. Atualize a página.",
        )

    return unique


def _set_user_queues(
    conn: sqlite3.Connection,
    user_id: str,
    queue_ids: list[str],
) -> None:
    conn.execute("DELETE FROM user_queues WHERE user_id = ?", (user_id,))
    conn.executemany(
        "INSERT INTO user_queues(user_id, queue_id) VALUES (?, ?)",
        [(user_id, queue_id) for queue_id in queue_ids],
    )


def _resolve_profile(
    conn: sqlite3.Connection,
    profile_id: str | None,
    role: str | None,
) -> sqlite3.Row | None:
    """Perfil escolhido; sem profile_id, usa o perfil padrão do nível (role)."""
    key = profile_id or role

    if not key:
        return None

    profile = conn.execute(
        "SELECT id, name, access FROM profiles WHERE id = ?",
        (key,),
    ).fetchone()

    if not profile:
        raise HTTPException(
            status_code=400,
            detail="O perfil escolhido não existe mais. Atualize a página.",
        )

    return profile


def _ensure_admin_remains(
    conn: sqlite3.Connection,
    exclude_ids: list[str],
) -> None:
    """Garante que sobra pelo menos um administrador ativo."""
    marks = ",".join("?" for _ in exclude_ids) or "''"
    others = conn.execute(
        f"""
        SELECT COUNT(*) FROM users
        WHERE role = 'admin' AND active = 1 AND id NOT IN ({marks})
        """,
        exclude_ids,
    ).fetchone()[0]

    if not others:
        raise HTTPException(
            status_code=400,
            detail="É preciso manter pelo menos um administrador ativo.",
        )


class UserInput(BaseModel):
    username: str = Field(
        min_length=1,
        max_length=80,
    )

    full_name: str = Field(default="", max_length=120)

    password: str = Field(
        min_length=10,
        max_length=256,
    )

    role: str = Field(
        default="tecnico",
        pattern="^(tecnico|admin)$",
    )

    profile_id: str | None = Field(default=None, max_length=64)

    queue_ids: list[str] = Field(default_factory=list, max_length=50)


@app.post("/api/admin/users/create")
def create_user_json(
    payload: UserInput,
    admin: dict[str, str] = Depends(require_admin),
):
    username = payload.username.strip()

    if not username or not re.fullmatch(r"[\w.@-]{2,80}", username):
        raise HTTPException(
            status_code=400,
            detail=(
                "Usuário inválido: use de 2 a 80 letras, números, "
                "ponto, hífen, sublinhado ou @, sem espaços."
            ),
        )

    user_id = str(uuid.uuid4())

    try:
        with db() as conn:
            queue_ids = _valid_queue_ids(conn, payload.queue_ids)
            profile = _resolve_profile(conn, payload.profile_id, payload.role)

            conn.execute(
                """
                INSERT INTO users(
                    id, username, full_name, password_hash, role,
                    profile_id, created_at
                )
                VALUES(?,?,?,?,?,?,?)
                """,
                (
                    user_id,
                    username,
                    payload.full_name.strip(),
                    hash_password(payload.password),
                    profile["access"],
                    profile["id"],
                    utc_now(),
                ),
            )

            _set_user_queues(conn, user_id, queue_ids)

    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Este usuário já existe.",
        )

    write_audit(
        admin["id"],
        "user_created",
        detail=f"{username}:{profile['name']}",
    )

    return {
        "ok": True,
        "id": user_id,
        "username": username,
        "role": profile["access"],
        "profile_name": profile["name"],
    }


class UserUpdateInput(BaseModel):
    full_name: str | None = Field(default=None, max_length=120)
    role: str | None = Field(default=None, pattern="^(tecnico|admin)$")
    profile_id: str | None = Field(default=None, max_length=64)
    active: bool | None = None
    queue_ids: list[str] | None = Field(default=None, max_length=50)
    password: str | None = Field(default=None, min_length=10, max_length=256)


@app.patch("/api/admin/users/{user_id}")
def update_user(
    user_id: str,
    payload: UserUpdateInput,
    admin: dict[str, str] = Depends(require_admin),
):
    changes: list[str] = []

    with db() as conn:
        target = conn.execute(
            "SELECT id, username, role, active, profile_id FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()

        if not target:
            raise HTTPException(
                status_code=404,
                detail="Usuário não encontrado.",
            )

        profile = None

        if payload.profile_id is not None or payload.role is not None:
            profile = _resolve_profile(conn, payload.profile_id, payload.role)

        new_role = profile["access"] if profile else target["role"]
        new_active = (
            bool(target["active"]) if payload.active is None else payload.active
        )

        if user_id == admin["id"] and (new_role != "admin" or not new_active):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Você não pode remover o próprio acesso de administrador "
                    "nem desativar a própria conta."
                ),
            )

        if target["role"] == "admin" and target["active"] and (
            new_role != "admin" or not new_active
        ):
            _ensure_admin_remains(conn, [user_id])

        if payload.full_name is not None:
            conn.execute(
                "UPDATE users SET full_name = ? WHERE id = ?",
                (payload.full_name.strip(), user_id),
            )
            changes.append("nome")

        if profile and profile["id"] != target["profile_id"]:
            conn.execute(
                "UPDATE users SET role = ?, profile_id = ? WHERE id = ?",
                (profile["access"], profile["id"], user_id),
            )
            changes.append(f"perfil={profile['name']}")

        if payload.active is not None and payload.active != bool(target["active"]):
            conn.execute(
                "UPDATE users SET active = ? WHERE id = ?",
                (1 if payload.active else 0, user_id),
            )
            changes.append("ativado" if payload.active else "desativado")

        if payload.queue_ids is not None:
            _set_user_queues(
                conn,
                user_id,
                _valid_queue_ids(conn, payload.queue_ids),
            )
            changes.append("filas")

        if payload.password:
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(payload.password), user_id),
            )
            changes.append("senha")

        # Conta desativada ou senha trocada: encerra as sessões abertas.
        if payload.password or (
            payload.active is False and target["active"]
        ):
            conn.execute(
                "DELETE FROM web_sessions WHERE user_id = ?",
                (user_id,),
            )

    if payload.password or payload.active is False:
        presence_clear(user_id)

    if changes:
        write_audit(
            admin["id"],
            "user_updated",
            detail=f"{target['username']}:{','.join(changes)}",
        )

    return {"ok": True, "changes": changes}


# ============================================================
# PERFIS DE USUÁRIO
# ============================================================
# Cada perfil tem um nome livre (ex.: Supervisor, Estagiário) e um nível de
# acesso: "admin" vê o Painel do Administrador, "tecnico" não.

@app.get("/api/admin/profiles")
def list_profiles(
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.name, p.access, p.builtin, p.created_at,
                   (SELECT COUNT(*) FROM users u
                    WHERE u.profile_id = p.id) AS member_count
            FROM profiles p
            ORDER BY p.builtin DESC, p.access DESC, p.name COLLATE NOCASE
            """
        ).fetchall()

    return {
        "items": [
            {**dict(row), "builtin": bool(row["builtin"])}
            for row in rows
        ]
    }


class ProfileInput(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    access: str = Field(default="tecnico", pattern="^(tecnico|admin)$")


def _clean_profile_name(name: str) -> str:
    name = " ".join(name.split())

    if len(name) < 2:
        raise HTTPException(
            status_code=400,
            detail="Informe um nome de perfil com pelo menos 2 caracteres.",
        )

    return name


@app.post("/api/admin/profiles")
def create_profile(
    payload: ProfileInput,
    admin: dict[str, str] = Depends(require_admin),
):
    name = _clean_profile_name(payload.name)
    profile_id = str(uuid.uuid4())

    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO profiles(id, name, access, builtin, created_at) "
                "VALUES (?, ?, ?, 0, ?)",
                (profile_id, name, payload.access, utc_now()),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe um perfil com esse nome.",
        )

    write_audit(admin["id"], "profile_created", detail=f"{name}:{payload.access}")

    return {"ok": True, "id": profile_id, "name": name, "access": payload.access}


@app.put("/api/admin/profiles/{profile_id}")
def update_profile(
    profile_id: str,
    payload: ProfileInput,
    admin: dict[str, str] = Depends(require_admin),
):
    name = _clean_profile_name(payload.name)

    try:
        with db() as conn:
            profile = conn.execute(
                "SELECT id, access, builtin FROM profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()

            if not profile:
                raise HTTPException(status_code=404, detail="Perfil não encontrado.")

            if profile["builtin"] and payload.access != profile["access"]:
                raise HTTPException(
                    status_code=400,
                    detail="O nível de acesso dos perfis padrão não pode ser alterado.",
                )

            if profile["access"] == "admin" and payload.access != "admin":
                members = [
                    row["id"]
                    for row in conn.execute(
                        "SELECT id FROM users WHERE profile_id = ?",
                        (profile_id,),
                    )
                ]

                if admin["id"] in members:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Você está neste perfil: tirar o acesso de "
                            "administrador dele removeria o seu próprio acesso."
                        ),
                    )

                if members:
                    _ensure_admin_remains(conn, members)

            conn.execute(
                "UPDATE profiles SET name = ?, access = ? WHERE id = ?",
                (name, payload.access, profile_id),
            )
            # O nível de acesso de quem usa o perfil acompanha a mudança.
            conn.execute(
                "UPDATE users SET role = ? WHERE profile_id = ?",
                (payload.access, profile_id),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe um perfil com esse nome.",
        )

    write_audit(admin["id"], "profile_updated", detail=f"{name}:{payload.access}")

    return {"ok": True, "id": profile_id, "name": name, "access": payload.access}


@app.delete("/api/admin/profiles/{profile_id}")
def delete_profile(
    profile_id: str,
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        profile = conn.execute(
            "SELECT name, access, builtin FROM profiles WHERE id = ?",
            (profile_id,),
        ).fetchone()

        if not profile:
            raise HTTPException(status_code=404, detail="Perfil não encontrado.")

        if profile["builtin"]:
            raise HTTPException(
                status_code=400,
                detail="Os perfis padrão (Técnico e Administrador) não podem ser excluídos.",
            )

        # Quem usava o perfil volta para o perfil padrão do mesmo nível de acesso.
        moved = conn.execute(
            "UPDATE users SET profile_id = ? WHERE profile_id = ?",
            (profile["access"], profile_id),
        ).rowcount

        conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))

    write_audit(admin["id"], "profile_deleted", detail=profile["name"])

    return {"ok": True, "moved": moved}


# ============================================================
# FILAS DE ATENDIMENTO
# ============================================================

@app.get("/api/admin/queues")
def list_queues(
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT q.id, q.name, q.created_at,
                   (SELECT COUNT(*) FROM user_queues uq
                    WHERE uq.queue_id = q.id) AS member_count
            FROM queues q
            ORDER BY q.name COLLATE NOCASE
            """
        ).fetchall()

    return {"items": [dict(row) for row in rows]}


class QueueInput(BaseModel):
    name: str = Field(min_length=1, max_length=60)


@app.post("/api/admin/queues")
def create_queue(
    payload: QueueInput,
    admin: dict[str, str] = Depends(require_admin),
):
    name = " ".join(payload.name.split())

    if len(name) < 2:
        raise HTTPException(
            status_code=400,
            detail="Informe um nome de fila com pelo menos 2 caracteres.",
        )

    queue_id = str(uuid.uuid4())

    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO queues(id, name, created_at) VALUES (?, ?, ?)",
                (queue_id, name, utc_now()),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe uma fila com esse nome.",
        )

    write_audit(admin["id"], "queue_created", detail=name)

    return {"ok": True, "id": queue_id, "name": name}


@app.put("/api/admin/queues/{queue_id}")
def rename_queue(
    queue_id: str,
    payload: QueueInput,
    admin: dict[str, str] = Depends(require_admin),
):
    name = " ".join(payload.name.split())

    if len(name) < 2:
        raise HTTPException(
            status_code=400,
            detail="Informe um nome de fila com pelo menos 2 caracteres.",
        )

    try:
        with db() as conn:
            updated = conn.execute(
                "UPDATE queues SET name = ? WHERE id = ?",
                (name, queue_id),
            ).rowcount
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe uma fila com esse nome.",
        )

    if not updated:
        raise HTTPException(status_code=404, detail="Fila não encontrada.")

    write_audit(admin["id"], "queue_renamed", detail=name)

    return {"ok": True, "id": queue_id, "name": name}


@app.delete("/api/admin/queues/{queue_id}")
def delete_queue(
    queue_id: str,
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        row = conn.execute(
            "SELECT name FROM queues WHERE id = ?",
            (queue_id,),
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Fila não encontrada.")

        conn.execute("DELETE FROM queues WHERE id = ?", (queue_id,))

    write_audit(admin["id"], "queue_deleted", detail=row["name"])

    return {"ok": True}


# ============================================================
# BASE DE CONHECIMENTO — CONSULTA
# ============================================================

def _fts_match_expr(query: str) -> str:
    tokens = search_tokens(query, max_tokens=8) if query else []
    # Prefixo: "agent" também encontra "agente".
    return " AND ".join('"' + token.replace('"', "") + '"*' for token in tokens)


@app.get("/api/knowledge/modules")
def knowledge_modules(
    user: dict[str, str] = Depends(get_current_user),
):
    """Quantidade de artigos da base por módulo da Central."""
    with db() as conn:
        rows = conn.execute(
            """
            SELECT module_id, MAX(module) AS module, COUNT(*) AS count
            FROM knowledge_docs
            GROUP BY module_id
            """
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()[0]

    items = []
    other = 0

    for row in rows:
        if row["module_id"] is None:
            other += row["count"]
            continue

        items.append(
            {
                "module_id": row["module_id"],
                "module": CENTRAL_MODULES.get(row["module_id"]) or row["module"] or f"Módulo {row['module_id']}",
                "count": row["count"],
            }
        )

    order = {mid: i for i, mid in enumerate(CENTRAL_FEATURED_MODULES)}
    items.sort(key=lambda m: (order.get(m["module_id"], 99), m["module"]))

    if other:
        items.append({"module_id": 0, "module": "Outros / sem módulo", "count": other})

    return {"items": items, "total": total}


@app.get("/api/knowledge")
def list_public_knowledge(
    module_id: int | None = None,
    q: str = "",
    page: int = 1,
    user: dict[str, str] = Depends(get_current_user),
):
    """Artigos da base, por módulo (0 = sem módulo) e/ou busca, paginados."""
    page = max(1, page)
    per_page = 50
    where = []
    params: list[Any] = []

    if module_id is not None:
        if module_id == 0:
            where.append("d.module_id IS NULL")
        else:
            where.append("d.module_id = ?")
            params.append(module_id)

    match_expr = _fts_match_expr(q.strip()[:200])

    if q.strip() and not match_expr:
        return {"items": [], "total": 0, "page": page, "per_page": per_page}

    with db() as conn:
        if match_expr:
            base = (
                "FROM knowledge_fts JOIN knowledge_docs d "
                "ON d.rowid = knowledge_fts.rowid WHERE knowledge_fts MATCH ?"
            )
            base_params: list[Any] = [match_expr]
            order_by = "ORDER BY bm25(knowledge_fts)"
        else:
            base = "FROM knowledge_docs d WHERE 1 = 1"
            base_params = []
            order_by = "ORDER BY d.module_id IS NULL, d.code DESC, d.created_at DESC"

        for clause in where:
            base += f" AND {clause}"

        all_params = base_params + params
        total = conn.execute(f"SELECT COUNT(*) {base}", all_params).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT d.id, d.title, d.url, d.source_name, d.created_at,
                   d.module, d.module_id, d.code
            {base}
            {order_by}
            LIMIT ? OFFSET ?
            """,
            all_params + [per_page, (page - 1) * per_page],
        ).fetchall()

    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "page": page,
        "per_page": per_page,
    }


# ------------------------------------------------------------
# Importação de módulos inteiros da Central (somente admin)
# ------------------------------------------------------------

CENTRAL_IMPORT_PAGE_SIZE = 100
CENTRAL_IMPORT_PAUSE = 1.5
_module_import_task: asyncio.Task | None = None
_module_import_current: int | None = None


def _import_status_update(module_id: int, **fields: Any) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT INTO central_module_imports(module_id, name)
            VALUES(?, ?)
            ON CONFLICT(module_id) DO NOTHING
            """,
            (module_id, CENTRAL_MODULES.get(module_id, f"Módulo {module_id}")),
        )

        if fields:
            assignments = ", ".join(f"{key} = ?" for key in fields)
            conn.execute(
                f"UPDATE central_module_imports SET {assignments} WHERE module_id = ?",
                [*fields.values(), module_id],
            )


async def _fetch_module_page(module_id: int, page: int) -> tuple[list[dict[str, Any]], int]:
    params = {
        "palavraChave": "",
        "numeroPagina": str(page),
        "linhasPorPagina": CENTRAL_IMPORT_PAGE_SIZE,
        "modulosSolucoes": str(module_id),
        "topicosTelefonia": "",
        "idTelaContabil": "",
        "isBuscarModuloGeral": False,
        "codigoSolucoesVinculadaMensagemErro": "",
        "areaTecnica": "false",
        "origem": "0",
        "visivelEm": "1,2",
    }
    last_error: Exception | None = None

    for attempt in range(3):
        try:
            return await central_request(params, timeout=40)
        except RuntimeError as exc:
            last_error = exc
            await asyncio.sleep(3 * (attempt + 1))

    raise RuntimeError(str(last_error))


async def run_module_import(module_id: int, user_id: str) -> None:
    global _module_import_current
    _module_import_current = module_id
    name = CENTRAL_MODULES.get(module_id, f"Módulo {module_id}")
    imported = 0

    try:
        await run_in_threadpool(
            _import_status_update,
            module_id,
            status="running",
            error="",
            imported=0,
            started_at=utc_now(),
            finished_at=None,
        )
        page = 1
        total = 0
        seen = 0

        while True:
            articles, total = await _fetch_module_page(module_id, page)

            if page == 1:
                await run_in_threadpool(_import_status_update, module_id, total=total)

            if not articles and seen >= total:
                break

            # Garante o módulo mesmo se a Central não o informar no artigo.
            for article in articles:
                article["module_id"] = article.get("module_id") or module_id
                article["module"] = article.get("module") or name

            imported += await run_in_threadpool(upsert_central_docs, articles)
            seen += CENTRAL_IMPORT_PAGE_SIZE
            await run_in_threadpool(_import_status_update, module_id, imported=imported)

            if seen >= total or page >= 200:
                break

            page += 1
            await asyncio.sleep(CENTRAL_IMPORT_PAUSE)

        try:
            fixed = await classify_unknown_docs()

            if fixed:
                log.info("Central: %s artigos antigos classificados por módulo", fixed)
        except Exception as exc:  # noqa: BLE001
            log.warning("Central: falha ao classificar artigos antigos: %s", exc)

        await run_in_threadpool(
            _import_status_update,
            module_id,
            status="done",
            imported=imported,
            finished_at=utc_now(),
        )
        await run_in_threadpool(
            write_audit,
            user_id,
            "central_module_imported",
            None,
            f"{name} ({module_id}): {imported} de {total} artigos",
        )
        log.info("Central: módulo %s importado (%s/%s)", name, imported, total)
    except Exception as exc:  # noqa: BLE001 — registra qualquer falha no painel
        log.warning("Central: falha ao importar módulo %s: %s", name, exc)
        await run_in_threadpool(
            _import_status_update,
            module_id,
            status="error",
            error=str(exc)[:300],
            imported=imported,
            finished_at=utc_now(),
        )
    finally:
        _module_import_current = None


async def classify_unknown_docs(limit: int = 40) -> int:
    """Descobre o módulo dos artigos da Central gravados sem módulo,
    pesquisando o título de cada um."""
    def pending() -> list[sqlite3.Row]:
        with db() as conn:
            return conn.execute(
                """
                SELECT id, title, code FROM knowledge_docs
                WHERE module_id IS NULL AND code IS NOT NULL
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    def save(doc_id: str, module_id: int, module: str) -> None:
        with db() as conn:
            conn.execute(
                "UPDATE knowledge_docs SET module_id = ?, module = ? WHERE id = ?",
                (module_id, module, doc_id),
            )

    fixed = 0

    for row in await run_in_threadpool(pending):
        try:
            results = await search_central(row["title"][:150], rows=10)
        except RuntimeError:
            break

        match = next(
            (a for a in results if a["code"] == row["code"] and a.get("module_id")),
            None,
        )

        if match:
            await run_in_threadpool(save, row["id"], match["module_id"], match["module"])
            fixed += 1

        await asyncio.sleep(0.5)

    return fixed


def _import_running() -> bool:
    return _module_import_task is not None and not _module_import_task.done()


@app.get("/api/admin/central/modules")
def central_modules_status(
    admin: dict[str, str] = Depends(require_admin),
):
    running = _import_running()

    with db() as conn:
        imports = {
            row["module_id"]: dict(row)
            for row in conn.execute("SELECT * FROM central_module_imports").fetchall()
        }
        counts = {
            row["module_id"]: row["count"]
            for row in conn.execute(
                "SELECT module_id, COUNT(*) AS count FROM knowledge_docs "
                "WHERE module_id IS NOT NULL GROUP BY module_id"
            ).fetchall()
        }

        # Importação interrompida (ex.: servidor reiniciado no meio).
        for module_id, item in imports.items():
            if item["status"] == "running" and not (running and _module_import_current == module_id):
                item["status"] = "error"
                item["error"] = "Importação interrompida. Clique em Atualizar para continuar."
                conn.execute(
                    "UPDATE central_module_imports SET status = 'error', error = ? WHERE module_id = ?",
                    (item["error"], module_id),
                )

    items = []

    for module_id, name in CENTRAL_MODULES.items():
        info = imports.get(module_id, {})
        items.append(
            {
                "module_id": module_id,
                "module": name,
                "featured": module_id in CENTRAL_FEATURED_MODULES,
                "local_count": counts.get(module_id, 0),
                "status": info.get("status", "idle"),
                "total": info.get("total", 0),
                "imported": info.get("imported", 0),
                "error": info.get("error", ""),
                "finished_at": info.get("finished_at"),
            }
        )

    return {"items": items, "running": _module_import_current if running else None}


@app.post("/api/admin/central/modules/{module_id}/import")
async def central_module_import(
    module_id: int,
    admin: dict[str, str] = Depends(require_admin),
):
    global _module_import_task

    if module_id not in CENTRAL_MODULES:
        raise HTTPException(status_code=404, detail="Módulo não encontrado.")

    if _import_running():
        current = CENTRAL_MODULES.get(_module_import_current or 0, "outro módulo")
        raise HTTPException(
            status_code=409,
            detail=f"Já existe uma importação em andamento ({current}). Aguarde terminar.",
        )

    get_http_client()
    _module_import_task = asyncio.create_task(run_module_import(module_id, admin["id"]))

    return {"ok": True, "module_id": module_id, "module": CENTRAL_MODULES[module_id]}


@app.delete("/api/admin/central/modules/{module_id}/docs")
def central_module_delete_docs(
    module_id: int,
    admin: dict[str, str] = Depends(require_admin),
):
    if _import_running() and _module_import_current == module_id:
        raise HTTPException(status_code=409, detail="Aguarde a importação deste módulo terminar.")

    with db() as conn:
        if module_id == 0:
            result = conn.execute("DELETE FROM knowledge_docs WHERE module_id IS NULL")
        else:
            result = conn.execute("DELETE FROM knowledge_docs WHERE module_id = ?", (module_id,))
            conn.execute("DELETE FROM central_module_imports WHERE module_id = ?", (module_id,))

    write_audit(
        admin["id"],
        "central_module_docs_deleted",
        detail=f"{CENTRAL_MODULES.get(module_id, module_id)}: {result.rowcount} artigos",
    )

    return {"ok": True, "deleted": result.rowcount}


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
