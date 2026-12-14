"""Rotas das configurações administrativas e status das integrações."""

from __future__ import annotations

import httpx
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from jdrel.config import DEFAULT_CENTRAL_URL, DEFAULT_GEMINI_MODEL, DEFAULT_GROQ_MODEL, MAX_VIDEO_MB
from jdrel.database import write_audit
from jdrel.deps import get_current_user, require_admin
from jdrel.http_client import get_http_client
from jdrel.schemas import KeyTestInput, MailTestInput, SettingsInput
from jdrel.services.accounts import GOOGLE_CALLBACK_PATH, google_client_secret, google_enabled, public_base_url
from jdrel.services.central import central_auto_search_enabled
from jdrel.services.mailer import MailError, disconnect_gmail, gmail_connected, gmail_sender, mail_configured, send_mail, smtp_settings
from jdrel.services.gemini import gemini_model
from jdrel.services.knowledge import knowledge_count
from jdrel.routes.attendances import procedures_count
from jdrel.settings_store import effective_setting, setting_get, setting_set, setting_source

router = APIRouter()


@router.get("/api/admin/settings")
def get_settings(
    request: Request,
    user: dict[str, str] = Depends(require_admin),
):
    mail = smtp_settings()

    return {
        # Login com o Google: o secret nunca volta, só se está cadastrado.
        "google_secret_configured": bool(google_client_secret()),
        "google_enabled": google_enabled(),
        "google_redirect_uri": public_base_url(request) + GOOGLE_CALLBACK_PATH,
        # E-mail de envio (recuperação de senha); a senha nunca volta.
        "smtp_host": mail["host"],
        "smtp_port": int(mail["port"]) if mail["port"].isdigit() else 587,
        "smtp_user": mail["user"],
        "smtp_from": effective_setting("SMTP_FROM", "SMTP_FROM"),
        "smtp_password_configured": bool(mail["password"]),
        "mail_configured": mail_configured(),
        # Envio pela API do Gmail (o Railway bloqueia SMTP); o token nunca volta.
        "gmail_connected": gmail_connected(),
        "gmail_sender": gmail_sender(),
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
        "google_client_id": effective_setting("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_ID"),
        "knowledge_count": knowledge_count(),
        "central_auto_search": central_auto_search_enabled(),
        "central_local_first": setting_get("CENTRAL_LOCAL_FIRST", "1") != "0",
        "keys_source": (
            "variáveis de ambiente"
            if setting_source("GEMINI_API_KEY", "GEMINI_API_KEY") == "env"
            else "armazenamento criptografado local"
        ),
    }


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


@router.post("/api/admin/settings/test")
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


@router.post("/api/admin/settings")
async def save_settings(
    payload: SettingsInput,
    request: Request,
    user: dict[str, str] = Depends(require_admin),
):
    client_id = (payload.google_client_id or "").strip()

    if client_id and not re.fullmatch(r"[\w.-]+\.apps\.googleusercontent\.com", client_id):
        raise HTTPException(
            status_code=400,
            detail="Client ID do Google inválido: ele termina em .apps.googleusercontent.com.",
        )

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
            (payload.gemini_model or "").strip() or gemini_model(),
        )

        if status == "invalid":
            raise HTTPException(status_code=400, detail=f"Gemini: {message}")

        checks["gemini"] = message

    return await run_in_threadpool(
        _save_settings, payload, groq_key, gemini_key, checks, user, request
    )


def _save_settings(
    payload: SettingsInput,
    groq_key: str,
    gemini_key: str,
    checks: dict[str, str],
    user: dict[str, str],
    request: Request,
) -> dict[str, Any]:
    if groq_key:
        setting_set("GROQ_API_KEY", groq_key)

    if gemini_key:
        setting_set("GEMINI_API_KEY", gemini_key)

    # None = campo não enviado: mantém o modelo atual.
    if payload.groq_model is not None:
        setting_set(
            "GROQ_MODEL",
            payload.groq_model.strip()
            or DEFAULT_GROQ_MODEL,
        )

    if payload.gemini_model is not None:
        setting_set(
            "GEMINI_MODEL",
            payload.gemini_model.strip()
            or DEFAULT_GEMINI_MODEL,
        )

    if payload.google_client_id is not None:
        setting_set("GOOGLE_CLIENT_ID", payload.google_client_id.strip())

    # Secret e senha: vazio mantém o valor guardado.
    if (payload.google_client_secret or "").strip():
        setting_set("GOOGLE_CLIENT_SECRET", payload.google_client_secret.strip())

    for key, value in (
        ("SMTP_HOST", payload.smtp_host),
        ("SMTP_USER", payload.smtp_user),
        ("SMTP_FROM", payload.smtp_from),
    ):
        if value is not None:
            setting_set(key, value.strip())

    if payload.smtp_port is not None:
        setting_set("SMTP_PORT", str(payload.smtp_port))

    if payload.smtp_password:
        # Senha de app do Google vem em blocos com espaços: "abcd efgh ...".
        setting_set("SMTP_PASSWORD", re.sub(r"\s+", "", payload.smtp_password))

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

    if payload.central_local_first is not None:
        setting_set(
            "CENTRAL_LOCAL_FIRST",
            "1" if payload.central_local_first else "0",
        )

    write_audit(
        user["id"],
        "admin_settings_updated",
    )

    return {**get_settings(request, user), "checks": checks}


@router.post("/api/admin/settings/test-mail")
async def test_mail(
    payload: MailTestInput,
    user: dict[str, str] = Depends(require_admin),
):
    """Envia um e-mail de teste (para o e-mail informado ou o do admin)."""
    to = payload.to.strip() or user.get("email") or ""

    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to):
        raise HTTPException(status_code=400, detail="Informe para qual e-mail enviar o teste.")

    if not await run_in_threadpool(mail_configured):
        raise HTTPException(status_code=400, detail="Conecte o Gmail (ou preencha e salve o SMTP) antes de testar.")

    try:
        await run_in_threadpool(
            send_mail,
            to,
            "JDREL HUB · E-mail de teste",
            "Tudo certo: o JDREL HUB consegue enviar e-mails (recuperação de senha).",
        )
    except MailError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {"ok": True, "message": f"E-mail de teste enviado para {to}."}


@router.post("/api/admin/settings/gmail-disconnect")
def gmail_disconnect(
    request: Request,
    user: dict[str, str] = Depends(require_admin),
):
    """Esquece a conta Gmail conectada (e revoga a autorização no Google)."""
    sender = gmail_sender()
    disconnect_gmail()
    write_audit(user["id"], "gmail_disconnected", None, sender)
    return get_settings(request, user)


@router.get("/api/status")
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
        # Atendimentos visíveis na Base de Procedimentos para este usuário.
        "procedures_count": procedures_count(user),
        "max_video_mb": MAX_VIDEO_MB,
    }
