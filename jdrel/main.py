"""Aplicação FastAPI: inicialização, segurança, página inicial e rotas."""

from __future__ import annotations

from contextlib import asynccontextmanager
import functools
import re

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from jdrel.config import APP_ENV, BASE_DIR, MAX_VIDEO_MB
from jdrel.http_client import close_http_client, open_http_client
from jdrel.routes import (
    admin_settings,
    admin_users,
    analysis,
    attendances,
    auth,
    capture,
    knowledge,
    onboarding,
)
from jdrel.database import init_db
from jdrel.security import get_fernet

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    get_fernet()
    open_http_client()

    try:
        yield
    finally:
        await close_http_client()


# Em produção a documentação automática (/docs, /redoc, /openapi.json)
# fica desligada: entregaria a qualquer visitante o mapa de toda a API.
_PUBLIC_DOCS = APP_ENV != "production"

app = FastAPI(
    title="JDREL HUB — Suporte IA",
    version="0.2.0",
    lifespan=lifespan,
    docs_url="/docs" if _PUBLIC_DOCS else None,
    redoc_url="/redoc" if _PUBLIC_DOCS else None,
    openapi_url="/openapi.json" if _PUBLIC_DOCS else None,
)

app.mount(
    "/static",
    StaticFiles(directory=BASE_DIR / "static"),
    name="static",
)

# A ordem é a mesma em que as rotas estavam declaradas no app.py antigo.
for module in (
    auth,
    attendances,
    capture,
    analysis,
    admin_settings,
    knowledge,
    admin_users,
    onboarding,
):
    app.include_router(module.router)


# Maior requisição aceita: a gravação de tela (o maior upload) + folga.
MAX_REQUEST_BYTES = (MAX_VIDEO_MB + 5) * 1024 * 1024

# Só recursos do próprio site, mais as fontes do Google e o WebSocket do
# Gemini Live. "blob:" em script-src: o AudioWorklet da transcrição ao vivo
# é carregado de um blob criado pelo próprio site. Limita o estrago de
# qualquer XSS (script de fora não carrega, dados não saem para outro site).
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self' blob:",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com",
        "img-src 'self' data: blob:",
        "media-src 'self' blob:",
        "connect-src 'self' wss://generativelanguage.googleapis.com",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)


@app.middleware("http")
async def limit_request_size(request: Request, call_next):
    """Recusa logo de saída um corpo maior que o limite (antes de o servidor
    gravar o upload inteiro em arquivo temporário)."""
    length = request.headers.get("content-length", "")

    if length.isdigit() and int(length) > MAX_REQUEST_BYTES:
        return JSONResponse(
            status_code=413,
            content={"detail": f"O envio excede o limite de {MAX_VIDEO_MB} MB."},
        )

    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)

    # setdefault: a rota de mídia usa um CSP próprio, mais restrito (sandbox).
    response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)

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


STATIC_DIR = BASE_DIR / "static"


@functools.lru_cache(maxsize=1)
def _index_html(version_key: str) -> str:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    # Cada CSS/JS referenciado no HTML ganha ?v=<versão>.
    return re.sub(
        r'"(/static/[^"?]+\.(?:css|js))"',
        lambda match: f'"{match.group(1)}?v={version_key}"',
        html,
    )


@app.get("/privacidade", response_class=HTMLResponse)
def privacy_policy():
    """Política de Privacidade (pública; o Google pede o link na tela de consentimento)."""
    return HTMLResponse((STATIC_DIR / "privacidade.html").read_text(encoding="utf-8"))


@app.get("/", response_class=HTMLResponse)
def index():
    # A versão muda quando qualquer arquivo do frontend muda (cache busting).
    files = [STATIC_DIR / "index.html"]
    files += [*STATIC_DIR.rglob("*.css"), *STATIC_DIR.rglob("*.js")]
    version_key = format(max(path.stat().st_mtime_ns for path in files), "x")

    return HTMLResponse(_index_html(version_key))


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "service": "jdrel-suporte-ia",
    }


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


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
):
    # Mesmo formato do FastAPI, sem ecoar o valor recebido: um número como
    # inf/NaN não cabe em JSON e transformava o 422 em erro 500.
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {key: error.get(key) for key in ("type", "loc", "msg")}
                for error in exc.errors()
            ],
        },
    )
