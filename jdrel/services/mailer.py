"""Envio de e-mail: pela API do Gmail (HTTPS) ou por SMTP.

O Railway bloqueia SMTP fora do plano Pro, então em produção o envio vai
pela API do Gmail: o administrador conecta uma conta Google uma vez no
painel (permissão só de enviar) e o site guarda o refresh_token
criptografado. Sem o Gmail conectado, usa o SMTP (ex.: desenvolvimento).
"""

from __future__ import annotations

import base64
from email.message import EmailMessage
from email.utils import formataddr
import html
import smtplib
import ssl
import threading
import time

import httpx

from jdrel.config import log
from jdrel.settings_store import effective_setting, setting_set

GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"

DEFAULT_SMTP_HOST = "smtp.gmail.com"

DEFAULT_SMTP_PORT = 587


def mask_email(address: str) -> str:
    """E-mail mascarado para o log (dado pessoal): gu***@jdrel.com.br."""
    local, _, domain = (address or "").partition("@")
    return f"{local[:2]}***@{domain}" if domain else "***"


class MailError(Exception):
    """Falha ao enviar (configuração errada, servidor recusou, sem rede)."""


def smtp_settings() -> dict[str, str]:
    user = effective_setting("SMTP_USER", "SMTP_USER").strip()
    return {
        "host": effective_setting("SMTP_HOST", "SMTP_HOST", DEFAULT_SMTP_HOST).strip() or DEFAULT_SMTP_HOST,
        "port": effective_setting("SMTP_PORT", "SMTP_PORT", str(DEFAULT_SMTP_PORT)).strip() or str(DEFAULT_SMTP_PORT),
        "user": user,
        "password": effective_setting("SMTP_PASSWORD", "SMTP_PASSWORD"),
        "from": effective_setting("SMTP_FROM", "SMTP_FROM").strip() or user,
    }


def smtp_configured() -> bool:
    config = smtp_settings()
    return bool(config["host"] and config["user"] and config["password"])


# ------------------------------------------------------------
# Gmail (API por HTTPS)
# ------------------------------------------------------------
def gmail_sender() -> str:
    """Conta Google conectada para enviar (vazio se não conectada)."""
    if not effective_setting("GMAIL_REFRESH_SECRET", "GMAIL_REFRESH_SECRET"):
        return ""
    return effective_setting("GMAIL_SENDER", "GMAIL_SENDER").strip()


def gmail_connected() -> bool:
    return bool(
        gmail_sender()
        and effective_setting("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_ID").strip()
        and effective_setting("GOOGLE_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET").strip()
    )


# Token de acesso (vale ~1 h) obtido com o refresh_token; reaproveitado
# entre os envios para não pedir um novo a cada e-mail.
_gmail_token: dict[str, object] = {}

_gmail_lock = threading.Lock()


def save_gmail_connection(sender: str, refresh_token: str) -> None:
    setting_set("GMAIL_REFRESH_SECRET", refresh_token)
    setting_set("GMAIL_SENDER", sender)
    with _gmail_lock:
        _gmail_token.clear()


def disconnect_gmail() -> None:
    """Esquece a conta conectada e revoga a autorização no Google."""
    refresh_token = effective_setting("GMAIL_REFRESH_SECRET", "GMAIL_REFRESH_SECRET")
    setting_set("GMAIL_REFRESH_SECRET", "")
    setting_set("GMAIL_SENDER", "")

    with _gmail_lock:
        _gmail_token.clear()

    if refresh_token:
        try:
            httpx.post(GOOGLE_REVOKE_URL, data={"token": refresh_token}, timeout=10)
        except httpx.HTTPError as exc:
            log.warning("Gmail: não foi possível revogar a autorização: %s", exc)


def _gmail_access_token(force_new: bool = False) -> str:
    with _gmail_lock:
        if not force_new and _gmail_token.get("expires", 0) > time.time() + 60:
            return str(_gmail_token["value"])

    try:
        response = httpx.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": effective_setting("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_ID").strip(),
                "client_secret": effective_setting("GOOGLE_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET").strip(),
                "refresh_token": effective_setting("GMAIL_REFRESH_SECRET", "GMAIL_REFRESH_SECRET"),
                "grant_type": "refresh_token",
            },
            timeout=15,
        )
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Gmail: falha ao renovar o acesso: %s", exc)
        raise MailError("Não foi possível falar com o Google agora. Tente de novo em instantes.")

    token = data.get("access_token") if isinstance(data, dict) else None

    if response.status_code != 200 or not token:
        log.warning("Gmail: o Google recusou o refresh_token (%s): %s", response.status_code, str(data)[:300])
        raise MailError(
            "A autorização do Gmail expirou ou foi revogada. Conecte o Gmail de novo no "
            "Painel do Administrador › Integrações."
        )

    with _gmail_lock:
        _gmail_token.update(value=token, expires=time.time() + int(data.get("expires_in", 3600)))

    return str(token)


def _send_with_gmail(message: EmailMessage) -> None:
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

    for attempt in range(2):
        token = _gmail_access_token(force_new=attempt > 0)

        try:
            response = httpx.post(
                GMAIL_SEND_URL,
                headers={"Authorization": f"Bearer {token}"},
                json={"raw": raw},
                timeout=20,
            )
        except httpx.HTTPError as exc:
            log.warning("Gmail: falha de conexão ao enviar: %s", exc)
            raise MailError("Não foi possível falar com o Google agora. Tente de novo em instantes.")

        # 401: token de acesso venceu antes da hora; pede outro uma vez.
        if response.status_code == 401 and attempt == 0:
            continue

        if response.status_code >= 400:
            log.warning("Gmail: envio recusado (%s): %s", response.status_code, response.text[:500])
            raise MailError(
                f"O Gmail recusou o envio (erro {response.status_code}). Confira se a Gmail API "
                "está ativada no Google Cloud e conecte o Gmail de novo no painel."
            )

        return


def mail_configured() -> bool:
    return gmail_connected() or smtp_configured()


def send_mail(to: str, subject: str, text: str, html_body: str | None = None) -> None:
    """Envia um e-mail (Gmail se conectado, senão SMTP). Síncrono: chame
    com run_in_threadpool ou em segundo plano."""
    use_gmail = gmail_connected()

    if not use_gmail and not smtp_configured():
        raise MailError("O envio de e-mail não está configurado.")

    config = smtp_settings()
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr(("JDREL HUB", gmail_sender() if use_gmail else config["from"]))
    message["To"] = to
    message.set_content(text)

    if html_body:
        message.add_alternative(html_body, subtype="html")

    if use_gmail:
        _send_with_gmail(message)
        return

    try:
        port = int(config["port"])
    except ValueError:
        raise MailError("Porta SMTP inválida.")

    try:
        if port == 465:
            with smtplib.SMTP_SSL(config["host"], port, timeout=20, context=ssl.create_default_context()) as smtp:
                smtp.login(config["user"], config["password"])
                smtp.send_message(message)
        else:
            with smtplib.SMTP(config["host"], port, timeout=20) as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(config["user"], config["password"])
                smtp.send_message(message)
    except smtplib.SMTPAuthenticationError:
        raise MailError(
            "O servidor de e-mail recusou o usuário/senha. Com Google Workspace, "
            "use uma senha de app (Conta Google › Segurança › Senhas de app)."
        )
    except (smtplib.SMTPException, OSError) as exc:
        log.warning("E-mail: falha ao enviar para %s: %s", mask_email(to), exc)
        raise MailError(f"Não foi possível enviar o e-mail ({str(exc)[:160]}).")


def _link_email(name: str, intro: str, button: str, link: str, note: str) -> tuple[str, str]:
    """(texto, html) de um e-mail com um único link de ação."""
    greeting = f"Olá, {name}!" if name else "Olá!"
    text = f"{greeting}\n\n{intro}\nAbra o link abaixo:\n\n{link}\n\n{note}\n"
    safe_link = html.escape(link, quote=True)
    html_body = f"""<!doctype html>
<html lang="pt-BR"><body style="font-family:Arial,sans-serif;background:#f4f5f9;padding:24px;color:#1d2238">
  <div style="max-width:480px;margin:auto;background:#fff;border-radius:10px;padding:28px">
    <h2 style="margin-top:0">JDREL HUB</h2>
    <p>{html.escape(greeting)}</p>
    <p>{html.escape(intro)}</p>
    <p style="text-align:center;margin:28px 0">
      <a href="{safe_link}" style="background:#ff7b00;color:#fff;text-decoration:none;padding:12px 22px;border-radius:7px;font-weight:bold">{html.escape(button)}</a>
    </p>
    <p style="font-size:13px;color:#555">{html.escape(note)}</p>
  </div>
</body></html>"""
    return text, html_body


def password_reset_email(name: str, link: str, minutes: int) -> tuple[str, str, str]:
    """(assunto, texto, html) do e-mail de recuperação de senha."""
    text, html_body = _link_email(
        name,
        "Recebemos um pedido para criar uma nova senha no JDREL HUB.",
        "Criar nova senha",
        link,
        f"O link vale por {minutes} minutos e só funciona uma vez. "
        "Se não foi você, ignore este e-mail: a sua senha continua a mesma.",
    )
    return "JDREL HUB · Criar uma nova senha", text, html_body


def email_confirmation_email(name: str, link: str, hours: int) -> tuple[str, str, str]:
    """(assunto, texto, html) do e-mail que confirma o cadastro."""
    text, html_body = _link_email(
        name,
        "Recebemos o cadastro deste e-mail no JDREL HUB. Confirme que o e-mail é seu para ativar a conta.",
        "Confirmar e-mail",
        link,
        f"O link vale por {hours} horas e só funciona uma vez. "
        "Se não foi você, ignore este e-mail: a conta não será ativada.",
    )
    return "JDREL HUB · Confirme o seu e-mail", text, html_body


def account_exists_email(name: str, site: str) -> tuple[str, str, str]:
    """(assunto, texto, html) de quando alguém tenta cadastrar um e-mail que
    já tem conta (a tela responde igual nos dois casos)."""
    text, html_body = _link_email(
        name,
        "Alguém tentou criar uma conta no JDREL HUB com este e-mail, mas você já tem cadastro. "
        "Para entrar, use Entrar (ou Entrar com o Google); se esqueceu a senha, use Esqueci a senha.",
        "Abrir o JDREL HUB",
        site,
        "Se não foi você, ignore este e-mail: nada mudou na sua conta.",
    )
    return "JDREL HUB · Você já tem uma conta", text, html_body
