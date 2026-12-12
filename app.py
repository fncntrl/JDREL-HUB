
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# ============================================================
# CONFIGURAÇÕES
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=True)

DATA_DIR = Path(os.getenv("APP_DATA_DIR", BASE_DIR / "data")).resolve()
STORAGE_DIR = Path(os.getenv("APP_STORAGE_DIR", BASE_DIR / "storage")).resolve()

DB_PATH = DATA_DIR / "app.db"

MAX_AUDIO_MB = int(os.getenv("MAX_AUDIO_UPLOAD_MB", "24"))
MAX_VIDEO_MB = int(os.getenv("MAX_VIDEO_UPLOAD_MB", "180"))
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
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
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

def setting_get(key: str, default: str = "") -> str:
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (key,),
        ).fetchone()

    if not row:
        return default

    value = row["value"]

    if key.endswith("_API_KEY"):
        try:
            return get_fernet().decrypt(value.encode()).decode()
        except (InvalidToken, ValueError):
            return ""

    return value


def setting_set(key: str, value: str) -> None:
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

app = FastAPI(
    title="JDREL HUB — Suporte IA",
    version="0.1.0",
)

app.mount(
    "/static",
    StaticFiles(directory=BASE_DIR / "static"),
    name="static",
)

@app.on_event("startup")
def startup() -> None:
    init_db()
    get_fernet()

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

@app.get("/")
async def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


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


@app.post("/api/login")
async def login(payload: LoginInput):
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?",
            (payload.username.strip(),),
        ).fetchone()

    if not row or not verify_password(
        payload.password,
        row["password_hash"],
    ):
        raise HTTPException(
            status_code=401,
            detail="Usuário ou senha inválidos.",
        )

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
async def logout(request: Request):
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
async def me(
    user: dict[str, str] = Depends(get_current_user),
):
    return {"user": user}


# ============================================================
# CRIAÇÃO E FINALIZAÇÃO DE ATENDIMENTOS
# ============================================================

@app.post("/api/attendances")
async def create_attendance(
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
async def finish_attendance(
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
    audio: UploadFile = File(...),
    user: dict[str, str] = Depends(get_current_user),
):
    attendance_row(attendance_id, user)

    if source not in {"cliente", "tecnico"}:
        raise HTTPException(
            status_code=400,
            detail="Fonte de áudio inválida.",
        )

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

    folder = attendance_dir(attendance_id) / f"audio_{source}"
    folder.mkdir(parents=True, exist_ok=True)

    path = folder / (
        f"{int(chunk_index):05d}_"
        f"{int(time.time() * 1000)}{suffix}"
    )

    path.write_bytes(data)

    api_key = effective_setting(
        "GROQ_API_KEY",
        "GROQ_API_KEY",
    )

    if not api_key:
        return {
            "saved": True,
            "transcribed": False,
            "text": "",
            "message": (
                "Áudio armazenado. Configure a chave da Groq "
                "para transcrever automaticamente."
            ),
        }

    model = effective_setting(
        "GROQ_MODEL",
        "GROQ_MODEL",
        "whisper-large-v3-turbo",
    )

    try:
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(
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
            )

        if response.status_code >= 400:
            detail = (
                "Falha na transcrição Groq: "
                + response.text[:700]
            )

            write_audit(
                user["id"],
                "transcription_error",
                attendance_id,
                detail,
            )

            return {
                "saved": True,
                "transcribed": False,
                "text": "",
                "message": detail,
            }

        result = response.json()

    except httpx.HTTPError as exc:
        return {
            "saved": True,
            "transcribed": False,
            "text": "",
            "message": (
                "Não foi possível acessar a Groq: "
                f"{str(exc)[:300]}"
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

    with db() as conn:
        current = conn.execute(
            """
            SELECT transcript_json
            FROM attendances
            WHERE id = ?
            """,
            (attendance_id,),
        ).fetchone()

        transcript = (
            safe_json(current["transcript_json"], [])
            if current
            else []
        )

        transcript.extend(segments)

        transcript.sort(
            key=lambda x: (
                float(x.get("start", 0)),
                x.get("source", ""),
            )
        )

        conn.execute(
            """
            UPDATE attendances
            SET transcript_json = ?
            WHERE id = ?
            """,
            (
                json.dumps(
                    transcript,
                    ensure_ascii=False,
                ),
                attendance_id,
            ),
        )

    if segments:
        write_audit(
            user["id"],
            "transcription_chunk",
            attendance_id,
            f"{source}: {len(segments)} segmentos",
        )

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
async def save_frames(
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
# UPLOAD DE GRAVAÇÃO DE TELA
# ============================================================

@app.post("/api/attendances/{attendance_id}/files/{kind}")
async def upload_attendance_file(
    attendance_id: str,
    kind: str,
    file: UploadFile = File(...),
    user: dict[str, str] = Depends(get_current_user),
):
    attendance_row(attendance_id, user)

    if kind not in {"screen_recording"}:
        raise HTTPException(
            status_code=400,
            detail="Tipo de arquivo não permitido.",
        )

    data = await file.read()

    if len(data) > MAX_VIDEO_MB * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=f"A gravação excede {MAX_VIDEO_MB} MB.",
        )

    path = attendance_dir(attendance_id) / (
        "screen_recording"
        + safe_suffix(
            file.filename or "screen.webm",
            file.content_type or "video/webm",
        )
    )

    path.write_bytes(data)

    write_audit(
        user["id"],
        "screen_recording_saved",
        attendance_id,
        f"{len(data)} bytes",
    )

    return {
        "saved": True,
        "bytes": len(data),
        "file": path.name,
    }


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


def knowledge_search(
    query: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    tokens = [
        token
        for token in re.findall(
            r"[\wÀ-ÿ]{3,}",
            query.lower(),
        )
        if token not in STOPWORDS
    ]

    if not tokens:
        return []

    with db() as conn:
        docs = conn.execute(
            """
            SELECT id, title, body, url, source_name
            FROM knowledge_docs
            """
        ).fetchall()

    ranked = []

    for doc in docs:
        haystack = (
            f"{doc['title']} {doc['body']}"
        ).lower()

        score = sum(
            haystack.count(token)
            for token in set(tokens)
        )

        if score:
            ranked.append((score, doc))

    ranked.sort(
        key=lambda pair: pair[0],
        reverse=True,
    )

    out = []

    max_score = ranked[0][0] if ranked else 1

    for score, doc in ranked[:limit]:
        body = re.sub(
            r"\s+",
            " ",
            doc["body"],
        ).strip()

        out.append(
            {
                "id": doc["id"],
                "title": doc["title"],
                "description": (
                    body[:450]
                    + ("…" if len(body) > 450 else "")
                ),
                "url": doc["url"],
                "source": doc["source_name"],
                "relevance": round(
                    min(0.99, score / max_score),
                    2,
                ),
            }
        )

    return out


def knowledge_candidates(
    query: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    tokens = [
        token
        for token in re.findall(
            r"[\wÀ-ÿ]{3,}",
            query.lower(),
        )
        if token not in STOPWORDS
    ]

    with db() as conn:
        docs = conn.execute(
            """
            SELECT id, title, body, url, source_name, created_at
            FROM knowledge_docs
            """
        ).fetchall()

    ranked = []

    for doc in docs:
        haystack = (
            f"{doc['title']} {doc['body']}"
        ).lower()

        score = (
            sum(
                haystack.count(token)
                for token in set(tokens)
            )
            if tokens
            else 0
        )

        ranked.append((score, doc))

    ranked.sort(
        key=lambda pair: (
            pair[0],
            pair[1]["created_at"],
        ),
        reverse=True,
    )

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
                score / max_score,
                3,
            ),
        }
        for score, doc in ranked[:limit]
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

async def gemini_call(
    prompt: str,
    image_paths: list[Path] | None = None,
) -> str:
    api_key = effective_setting(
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

    model = effective_setting(
        "GEMINI_MODEL",
        "GEMINI_MODEL",
        "gemini-3.8-flash",
    )

    parts: list[dict[str, Any]] = [
        {"text": prompt}
    ]

    for path in (image_paths or [])[:12]:
        try:
            data = path.read_bytes()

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
                        "data": base64.b64encode(
                            data
                        ).decode(),
                    }
                }
            )

        except OSError:
            continue

    url = (
        "https://generativelanguage.googleapis.com/"
        f"v1beta/models/{model}:generateContent"
    )

    try:
        async with httpx.AsyncClient(timeout=180) as client:
            response = await client.post(
                url,
                params={"key": api_key},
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
# ANÁLISE DO ATENDIMENTO
# ============================================================

@app.post("/api/attendances/{attendance_id}/analyze")
async def analyze_attendance(
    attendance_id: str,
    payload: AnalyzeInput,
    user: dict[str, str] = Depends(get_current_user),
):
    row = attendance_row(attendance_id, user)

    segments = safe_json(
        row["transcript_json"],
        [],
    )

    transcript = transcript_as_text(segments)

    if not transcript and not payload.notes.strip():
        raise HTTPException(
            status_code=400,
            detail=(
                "Ainda não há transcrição. Configure a Groq "
                "ou informe notas do atendimento."
            ),
        )

    search_text = (
        transcript + "\n" + payload.notes
    )[:10000]

    candidates = knowledge_candidates(
        search_text,
        limit=20,
    )

    folder = attendance_dir(
        attendance_id
    ) / "frames"

    frames = (
        sorted(folder.glob("frame_*.jpg"))
        + sorted(folder.glob("frame_*.png"))
    )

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

    return {
        "analysis": analysis,
        "articles": selected_articles,
        "frames_used": min(len(frames), 12),
        "model": effective_setting(
            "GEMINI_MODEL",
            "GEMINI_MODEL",
            "gemini-3.8-flash",
        ),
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
    row = attendance_row(attendance_id, user)

    segments = safe_json(
        row["transcript_json"],
        [],
    )

    analysis = safe_json(
        row["analysis_json"],
        {},
    )

    articles = safe_json(
        row["central_json"],
        [],
    )

    transcript = transcript_as_text(segments)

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

Retorne SOMENTE JSON com a chave 'registro'.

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
- Não repita conversa informal.
- Não exponha dados pessoais desnecessários.
- {length_instruction}

TRANSCRIÇÃO:
{transcript or '(sem transcrição automática)'}

ANÁLISE CONTEXTUAL E VISUAL:
{json.dumps(analysis, ensure_ascii=False)}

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

    with db() as conn:
        conn.execute(
            """
            UPDATE attendances
            SET sgd_text = ?
            WHERE id = ?
            """,
            (
                register,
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

    return {
        "registro": register,
        "model": effective_setting(
            "GEMINI_MODEL",
            "GEMINI_MODEL",
            "gemini-3.8-flash",
        ),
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
    row = attendance_row(attendance_id, user)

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
{transcript_as_text(safe_json(row['transcript_json'], []))}
"""

    raw = await gemini_call(prompt)

    validation = extract_json(raw)

    write_audit(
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
async def list_attendances(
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
                    a.sgd_text,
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
                    status,
                    sgd_text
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
async def get_attendance(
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
        "transcript": safe_json(
            row["transcript_json"],
            [],
        ),
        "analysis": safe_json(
            row["analysis_json"],
            {},
        ),
        "articles": safe_json(
            row["central_json"],
            [],
        ),
        "sgd_text": row["sgd_text"],
        "notes": row["notes"],
    }


# ============================================================
# VERSÕES DO SGD
# ============================================================

@app.get("/api/attendances/{attendance_id}/versions")
async def get_sgd_versions(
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
async def get_settings(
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
            "whisper-large-v3-turbo",
        ),
        "gemini_model": effective_setting(
            "GEMINI_MODEL",
            "GEMINI_MODEL",
            "gemini-3.8-flash",
        ),
        "central_url": effective_setting(
            "CENTRAL_URL",
            "CENTRAL_URL",
            "https://suporte.dominioatendimento.com/central/faces/central-solucoes.html",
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
        default="whisper-large-v3-turbo",
        max_length=100,
    )

    gemini_model: str = Field(
        default="gemini-3.8-flash",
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

    if payload.groq_api_key.strip():
        setting_set(
            "GROQ_API_KEY",
            payload.groq_api_key.strip(),
        )

    if payload.gemini_api_key.strip():
        setting_set(
            "GEMINI_API_KEY",
            payload.gemini_api_key.strip(),
        )

    setting_set(
        "GROQ_MODEL",
        payload.groq_model.strip()
        or "whisper-large-v3-turbo",
    )

    setting_set(
        "GEMINI_MODEL",
        payload.gemini_model.strip()
        or "gemini-3.8-flash",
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

    return await get_settings(user)


# ============================================================
# IMPORTAÇÃO DA BASE DE CONHECIMENTO
# ============================================================

@app.post("/api/admin/knowledge/import")
async def import_knowledge(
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

    data = await file.read()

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
# USUÁRIOS ADMINISTRATIVOS
# ============================================================

@app.get("/api/admin/users")
async def list_users(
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
async def create_user_json(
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
async def list_public_knowledge(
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
async def list_knowledge(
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
async def delete_knowledge(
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
async def save_sgd(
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


# ============================================================
# STATUS DAS INTEGRAÇÕES
# ============================================================

@app.get("/api/status")
async def integration_status(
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
