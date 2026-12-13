"""Envio de e-mail por SMTP (ex.: Google Workspace com senha de app)."""

from __future__ import annotations

from email.message import EmailMessage
from email.utils import formataddr
import html
import smtplib
import ssl

from jdrel.config import log
from jdrel.settings_store import effective_setting

DEFAULT_SMTP_HOST = "smtp.gmail.com"

DEFAULT_SMTP_PORT = 587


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


def mail_configured() -> bool:
    config = smtp_settings()
    return bool(config["host"] and config["user"] and config["password"])


def send_mail(to: str, subject: str, text: str, html_body: str | None = None) -> None:
    """Envia um e-mail. Síncrono: chame com run_in_threadpool."""
    config = smtp_settings()

    if not mail_configured():
        raise MailError("O envio de e-mail não está configurado.")

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr(("JDREL HUB", config["from"]))
    message["To"] = to
    message.set_content(text)

    if html_body:
        message.add_alternative(html_body, subtype="html")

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
        log.warning("E-mail: falha ao enviar para %s: %s", to, exc)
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
