"""Configuração: caminhos, variáveis de ambiente e constantes gerais."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

# Raiz do projeto (a pasta acima de jdrel/).
BASE_DIR = Path(__file__).resolve().parent.parent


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


# Registro SGD: tempo máximo do modelo principal antes do reserva (o normal
# é ~15 s; com o Google sobrecarregado ele passava de 75 s).
GEMINI_PRIMARY_TIMEOUT = float(os.getenv("GEMINI_PRIMARY_TIMEOUT", "40"))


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

# Domínio do e-mail corporativo: só ele pode criar conta (formulário ou
# Google) e técnicos entram somente pelo e-mail.
ALLOWED_EMAIL_DOMAIN = (
    os.getenv("ALLOWED_EMAIL_DOMAIN", "jdrel.com.br").strip().lower().lstrip("@")
    or "jdrel.com.br"
)

DATA_DIR.mkdir(parents=True, exist_ok=True)

STORAGE_DIR.mkdir(parents=True, exist_ok=True)


# Logs aparecem no terminal do uvicorn.
log = logging.getLogger("uvicorn.error")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
