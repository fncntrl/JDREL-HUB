"""Aplicação FastAPI: inicialização, segurança, página inicial e rotas."""

from __future__ import annotations

from contextlib import asynccontextmanager
import functools
import re

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from jdrel.config import APP_ENV, BASE_DIR
from jdrel.http_client import close_http_client, open_http_client
from jdrel.routes import (
    admin_settings,
    admin_users,
    analysis,
    attendances,
    auth,
    capture,
    knowledge,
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

# A ordem é a mesma em que as rotas estavam declaradas no app.py antigo.
for module in (
    auth,
    attendances,
    capture,
    analysis,
    admin_settings,
    knowledge,
    admin_users,
):
    app.include_router(module.router)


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
        "version": app.version,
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
