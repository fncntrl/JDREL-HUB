"""Envio de e-mail pela API do Gmail (HTTPS): o Railway bloqueia SMTP fora
do plano Pro. O Google é simulado: nenhum teste acessa a internet."""

import base64
import email
import time
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from jdrel.database import db
from jdrel.main import app
from jdrel.services import accounts, mailer
from jdrel.services.mailer import MailError, save_gmail_connection, send_mail
from jdrel.settings_store import setting_set

CLIENT_ID = "123456-teste.apps.googleusercontent.com"
SENDER = "naoresponda@jdrel.com.br"


@pytest.fixture
def google_app(admin):
    """Login com o Google configurado; no fim, desconecta o Gmail."""
    setting_set("GOOGLE_CLIENT_ID", CLIENT_ID)
    setting_set("GOOGLE_CLIENT_SECRET", "segredo-teste")
    mailer._gmail_token.clear()
    yield
    for key in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GMAIL_REFRESH_SECRET", "GMAIL_SENDER"):
        setting_set(key, "")
    mailer._gmail_token.clear()


@pytest.fixture
def gmail_api(monkeypatch):
    """API do Gmail simulada (renovar o acesso, enviar e revogar)."""

    class Api:
        sent: list = []
        token_calls: int = 0
        revoked: list = []
        refresh_ok = True
        send_status = [200]

    api = Api()
    api.sent, api.revoked, api.send_status = [], [], [200]

    def fake_post(url, data=None, json=None, headers=None, timeout=None):
        request = httpx.Request("POST", url)
        if url == mailer.GOOGLE_TOKEN_URL:
            api.token_calls += 1
            assert data["refresh_token"] == "refresh-do-teste" and data["grant_type"] == "refresh_token"
            if not api.refresh_ok:
                return httpx.Response(400, json={"error": "invalid_grant"}, request=request)
            return httpx.Response(200, json={"access_token": f"acesso-{api.token_calls}", "expires_in": 3600}, request=request)
        if url == mailer.GMAIL_SEND_URL:
            status = api.send_status.pop(0) if api.send_status else 200
            if status == 200:
                api.sent.append({"auth": headers["Authorization"], "raw": json["raw"]})
            return httpx.Response(status, json={}, request=request)
        if url == mailer.GOOGLE_REVOKE_URL:
            api.revoked.append(data["token"])
            return httpx.Response(200, request=request)
        raise AssertionError(f"URL inesperada: {url}")

    monkeypatch.setattr(mailer.httpx, "post", fake_post)
    return api


def _decode(raw):
    return email.message_from_bytes(base64.urlsafe_b64decode(raw))


def test_envio_pelo_gmail_sem_smtp(google_app, gmail_api):
    save_gmail_connection(SENDER, "refresh-do-teste")
    assert mailer.mail_configured() and not mailer.smtp_configured()

    send_mail("pessoa@jdrel.com.br", "Assunto de teste", "Corpo do e-mail", "<p>Corpo</p>")
    send_mail("outra@jdrel.com.br", "Segundo", "Corpo")

    assert len(gmail_api.sent) == 2
    assert gmail_api.token_calls == 1  # o acesso é reaproveitado entre os envios
    message = _decode(gmail_api.sent[0]["raw"])
    assert message["To"] == "pessoa@jdrel.com.br" and message["Subject"] == "Assunto de teste"
    assert SENDER in message["From"] and gmail_api.sent[0]["auth"] == "Bearer acesso-1"


def test_gmail_pede_acesso_novo_quando_o_atual_vence(google_app, gmail_api):
    save_gmail_connection(SENDER, "refresh-do-teste")
    gmail_api.send_status = [401, 200]
    send_mail("pessoa@jdrel.com.br", "Assunto", "Corpo")
    assert gmail_api.token_calls == 2 and len(gmail_api.sent) == 1


def test_gmail_com_autorizacao_revogada_avisa_para_reconectar(google_app, gmail_api):
    save_gmail_connection(SENDER, "refresh-do-teste")
    gmail_api.refresh_ok = False
    with pytest.raises(MailError, match="Conecte o Gmail de novo"):
        send_mail("pessoa@jdrel.com.br", "Assunto", "Corpo")


def test_gmail_recusa_envio(google_app, gmail_api):
    save_gmail_connection(SENDER, "refresh-do-teste")
    gmail_api.send_status = [403]
    with pytest.raises(MailError, match="Gmail API"):
        send_mail("pessoa@jdrel.com.br", "Assunto", "Corpo")


def test_cadastro_funciona_com_o_gmail_conectado(google_app, gmail_api):
    """Sem SMTP (bloqueado no Railway), o cadastro com senha envia o link pelo Gmail."""
    save_gmail_connection(SENDER, "refresh-do-teste")
    address = f"pessoa_{uuid.uuid4().hex[:8]}@jdrel.com.br"
    response = TestClient(app).post(
        "/api/register", json={"full_name": "Pessoa Gmail", "email": address, "password": "SenhaTecnico12345"}
    )
    assert response.status_code == 200, response.text
    message = _decode(gmail_api.sent[-1]["raw"])
    assert message["To"] == address and "confirm=" in message.get_payload(0).get_payload(decode=True).decode()


# ------------------------------------------------------------
# Conectar Gmail no painel (OAuth com permissão de envio)
# ------------------------------------------------------------
@pytest.fixture
def google_oauth(monkeypatch, google_app):
    """Página de autorização e /token do Google simulados."""
    issued: dict[str, dict] = {}
    pending: dict = {}

    class FakeClient:
        async def post(self, url, data=None, **kwargs):
            if url == accounts.GOOGLE_TOKEN_URL:
                token = issued.get(data["code"])
                return httpx.Response(200, json=token) if token else httpx.Response(400, json={"error": "invalid_grant"})
            assert url == accounts.GOOGLE_TOKENINFO_URL
            return httpx.Response(200, json=pending["claims"])

    monkeypatch.setattr(accounts, "get_http_client", lambda: FakeClient())

    def authorize(client, email_addr=SENDER, scope=None, start_status=303):
        start = client.get("/api/auth/google/gmail/start", follow_redirects=False)
        location = urlparse(start.headers.get("location", ""))
        if location.netloc != "accounts.google.com":
            return start, None
        params = parse_qs(location.query)
        code = uuid.uuid4().hex
        issued[code] = {
            "id_token": "id-" + code,
            "refresh_token": "refresh-do-teste",
            "scope": scope or f"openid email {accounts.GMAIL_SEND_SCOPE}",
        }
        pending["claims"] = {
            "aud": CLIENT_ID, "iss": "https://accounts.google.com", "sub": uuid.uuid4().hex,
            "email": email_addr, "email_verified": "true", "exp": str(int(time.time()) + 600),
            "nonce": params["nonce"][0],
        }
        back = client.get(
            "/api/auth/google/callback", params={"code": code, "state": params["state"][0]}, follow_redirects=False
        )
        return back, params

    return authorize


def test_conectar_gmail_pelo_painel(admin, google_oauth, gmail_api):
    back, params = google_oauth(admin)
    # Pede só a permissão de envio, com acesso offline (refresh_token).
    assert accounts.GMAIL_SEND_SCOPE in params["scope"][0] and "gmail.readonly" not in params["scope"][0]
    assert params["access_type"] == ["offline"] and "consent" in params["prompt"][0]
    assert back.status_code == 303 and back.headers["location"] == "/?gmail=connected"

    settings = admin.get("/api/admin/settings")
    data = settings.json()
    assert data["gmail_connected"] is True and data["gmail_sender"] == SENDER and data["mail_configured"] is True
    assert "refresh-do-teste" not in settings.text
    with db() as conn:
        stored = conn.execute("SELECT value FROM settings WHERE key = 'GMAIL_REFRESH_SECRET'").fetchone()[0]
    assert stored and "refresh-do-teste" not in stored  # criptografado

    # O e-mail de teste do painel sai pelo Gmail.
    assert admin.post("/api/admin/settings/test-mail", json={"to": "pessoa@jdrel.com.br"}).status_code == 200
    assert _decode(gmail_api.sent[-1]["raw"])["To"] == "pessoa@jdrel.com.br"

    disconnected = admin.post("/api/admin/settings/gmail-disconnect").json()
    assert disconnected["gmail_connected"] is False and gmail_api.revoked == ["refresh-do-teste"]


def test_conectar_gmail_exige_admin_e_permissao_de_envio(admin, make_user, google_oauth):
    _, tech = make_user()
    start = tech.get("/api/auth/google/gmail/start", follow_redirects=False)
    assert start.headers["location"] == "/?gmail=forbidden"
    anonymous = TestClient(app).get("/api/auth/google/gmail/start", follow_redirects=False)
    assert anonymous.headers["location"] == "/?gmail=expired"

    back, _ = google_oauth(admin, scope="openid email")
    assert back.headers["location"] == "/?gmail=scope"
    back, _ = google_oauth(admin, email_addr="alguem@gmail.com")
    assert back.headers["location"] == "/?gmail=domain"
    assert admin.get("/api/admin/settings").json()["gmail_connected"] is False


def test_gmail_sem_login_com_google_configurado(admin):
    setting_set("GOOGLE_CLIENT_ID", "")
    start = admin.get("/api/auth/google/gmail/start", follow_redirects=False)
    assert start.headers["location"] == "/?gmail=google_off"
