"""Cliente HTTP compartilhado (Gemini, Groq e Central de Soluções)."""

from __future__ import annotations

import httpx

from fastapi import HTTPException

http_client: httpx.AsyncClient | None = None


def open_http_client() -> None:
    """Cria o cliente compartilhado: reaproveita conexões TLS com Groq/Gemini."""
    global http_client

    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(180, connect=15),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    )


async def close_http_client() -> None:
    global http_client

    if http_client is not None:
        await http_client.aclose()

    http_client = None


def get_http_client() -> httpx.AsyncClient:
    if http_client is None:
        raise HTTPException(
            status_code=503,
            detail="Serviço ainda inicializando.",
        )

    return http_client
