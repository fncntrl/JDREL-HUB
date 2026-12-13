"""Contas: cadastro com e-mail corporativo, login por e-mail e login com o Google."""

import re
import sqlite3
import time
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from jdrel.database import _migration_10_user_email, db
from jdrel.main import app
from jdrel.security import hash_password
from jdrel.services import accounts
from jdrel.settings_store import setting_set

from conftest import ADMIN, PASSWORD, new_client

CLIENT_ID = "123456-teste.apps.googleusercontent.com"


def _email():
    return f"pessoa_{uuid.uuid4().hex[:8]}@jdrel.com.br"


def test_config_publica_da_tela_de_login(admin):
    data = TestClient(app).get("/api/auth/config").json()
    assert data["email_domain"] == "jdrel.com.br"
    assert data["google_enabled"] is False and "google_client_id" not in data


def _confirm_token(message):
    return parse_qs(urlparse(re.search(r"http\S+", message["text"]).group(0)).query)["confirm"][0]


def _register(email, password=PASSWORD, name="Maria Teste"):
    return TestClient(app).post("/api/register", json={"full_name": name, "email": email, "password": password})


def test_cadastro_com_email_corporativo(mailbox):
    email = _email()
    response = _register(email.upper())
    assert response.status_code == 200, response.text
    assert response.json()["pending"] is True and "jdrel_session" not in response.headers.get("set-cookie", "")

    # Antes de confirmar o e-mail a conta não entra (nem com a senha certa).
    before = TestClient(app).post("/api/login", json={"username": email, "password": PASSWORD})
    assert before.status_code == 403 and "Confirme o seu e-mail" in before.json()["detail"]

    assert [m["to"] for m in mailbox] == [email]
    assert "http://testserver/?confirm=" in mailbox[0]["text"]
    token = _confirm_token(mailbox[0])

    client = TestClient(app)
    confirmed = client.post("/api/register/confirm", json={"token": token})
    assert confirmed.status_code == 200, confirmed.text
    me = client.get("/api/me").json()["user"]
    assert me["email"] == email and me["role"] == "tecnico" and me["full_name"] == "Maria Teste"
    # Já pode usar o sistema, mas não o painel do administrador.
    assert client.post("/api/attendances", json={}).status_code == 200
    assert client.get("/api/admin/users").status_code == 403

    # Entra de novo pelo e-mail (maiúsculas não importam); o link não vale de novo.
    assert new_client(email.upper()).get("/api/me").status_code == 200
    assert TestClient(app).post("/api/register/confirm", json={"token": token}).status_code == 400
    # Cadastrar de novo um e-mail que já tem conta: mesma resposta (não revela
    # quem tem conta), e o dono recebe um aviso em vez de um link.
    again = _register(email, name="Outra")
    assert again.status_code == 200 and again.json() == response.json()
    assert "já tem cadastro" in mailbox[-1]["text"] and "confirm=" not in mailbox[-1]["text"]


def test_cadastro_sem_envio_de_email_configurado(admin):
    """Sem SMTP não há como confirmar o e-mail: o cadastro com senha fica fechado."""
    setting_set("SMTP_PASSWORD", "")
    response = _register(_email())
    assert response.status_code == 503
    assert "Google" in response.json()["detail"]


def test_cadastro_de_email_alheio_nao_da_acesso(mailbox):
    """Falha C1: cadastrar o e-mail de um colega não dá acesso à conta dele."""
    email = _email()
    assert _register(email, password="SenhaDoIntruso123").status_code == 200
    intruder_link = _confirm_token(mailbox[-1])
    # Sem abrir o e-mail, o intruso não entra.
    assert TestClient(app).post("/api/login", json={"username": email, "password": "SenhaDoIntruso123"}).status_code == 403

    # O dono de verdade se cadastra de novo: só o link novo vale, com a senha dele.
    assert _register(email, password="SenhaDoDono12345", name="Dono").status_code == 200
    assert TestClient(app).post("/api/register/confirm", json={"token": intruder_link}).status_code == 400
    assert TestClient(app).post("/api/register/confirm", json={"token": _confirm_token(mailbox[-1])}).status_code == 200
    assert TestClient(app).post("/api/login", json={"username": email, "password": "SenhaDoIntruso123"}).status_code == 401
    assert new_client(email, "SenhaDoDono12345").get("/api/me").json()["user"]["full_name"] == "Dono"


def test_link_de_confirmacao_vence(mailbox):
    email = _email()
    _register(email)
    with db() as conn:
        conn.execute("UPDATE email_verifications SET expires_at = '2000-01-01T00:00:00+00:00' WHERE used_at IS NULL")
    assert TestClient(app).post("/api/register/confirm", json={"token": _confirm_token(mailbox[-1])}).status_code == 400
    assert TestClient(app).post("/api/register/confirm", json={"token": "x" * 40}).status_code == 400


def test_limite_de_links_de_confirmacao(mailbox):
    email = _email()
    for _ in range(3):
        assert _register(email).status_code == 200
    assert _register(email).status_code == 429
    assert len(mailbox) == 3


def test_esqueci_a_senha_confirma_o_cadastro(mailbox):
    """Abrir o link de nova senha também prova que o e-mail é da pessoa."""
    email = _email()
    _register(email)
    TestClient(app).post("/api/password/forgot", json={"email": email})
    token = _reset_token(mailbox[-1])
    assert TestClient(app).post("/api/password/reset", json={"token": token, "password": "NovaSenha123456"}).status_code == 200
    assert new_client(email, "NovaSenha123456").get("/api/me").status_code == 200


@pytest.mark.parametrize("email", ["fulano@gmail.com", "fulano@jdrel.com.br.evil.com", "semarroba", "a b@jdrel.com.br"])
def test_cadastro_recusa_email_de_fora(email):
    response = TestClient(app).post("/api/register", json={"full_name": "Fulano", "email": email, "password": PASSWORD})
    assert response.status_code in (400, 422)


def test_cadastro_senha_curta():
    response = TestClient(app).post("/api/register", json={"full_name": "Fulano", "email": _email(), "password": "curta"})
    assert response.status_code == 422


def test_tecnico_nao_entra_pelo_usuario(admin):
    """Só administradores entram pelo nome de usuário."""
    username = f"antigo_{uuid.uuid4().hex[:6]}"
    with db() as conn:
        conn.execute(
            "INSERT INTO users(id, username, password_hash, role, profile_id, created_at) VALUES (?,?,?,?,?,datetime('now'))",
            (str(uuid.uuid4()), username, hash_password(PASSWORD), "tecnico", "tecnico"),
        )
    response = TestClient(app).post("/api/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 403
    assert "e-mail corporativo" in response.json()["detail"]
    # Senha errada continua sendo só "inválidos" (não revela a conta).
    wrong = TestClient(app).post("/api/login", json={"username": username, "password": "x" * 12})
    assert wrong.status_code == 401

    # O administrador continua entrando pelo usuário.
    assert new_client(ADMIN["username"], ADMIN["password"]).get("/api/me").status_code == 200


def test_admin_cadastra_email_do_tecnico(admin, tech):
    user, _ = tech
    no_email = admin.post("/api/admin/users/create", json={"username": "sem.email", "password": PASSWORD})
    assert no_email.status_code == 400
    gmail = admin.post("/api/admin/users/create", json={"email": "x@gmail.com", "password": PASSWORD})
    assert gmail.status_code == 400
    # Administrador pode ficar sem e-mail.
    admin_user = admin.post("/api/admin/users/create", json={"username": f"adm_{uuid.uuid4().hex[:6]}", "password": PASSWORD, "profile_id": "admin"})
    assert admin_user.status_code == 200

    novo = _email()
    assert admin.patch(f"/api/admin/users/{user['id']}", json={"email": novo}).status_code == 200
    assert new_client(novo).get("/api/me").json()["user"]["email"] == novo
    assert admin.patch(f"/api/admin/users/{user['id']}", json={"email": ""}).status_code == 400

    taken = admin.post("/api/admin/users/create", json={"email": _email(), "password": PASSWORD}).json()
    assert admin.patch(f"/api/admin/users/{taken['id']}", json={"email": novo}).status_code == 409


def test_google_no_painel_secret_nunca_volta(admin):
    assert admin.post("/api/admin/settings", json={"google_client_id": "qualquer-coisa"}).status_code == 400
    saved = admin.post("/api/admin/settings", json={"google_client_id": CLIENT_ID, "google_client_secret": "segredo-123"})
    assert saved.status_code == 200
    data = saved.json()
    assert data["google_client_id"] == CLIENT_ID and data["google_secret_configured"] is True
    assert data["google_redirect_uri"] == "http://testserver/api/auth/google/callback"
    assert "segredo-123" not in saved.text
    assert TestClient(app).get("/api/auth/config").json()["google_enabled"] is True
    with db() as conn:
        stored = conn.execute("SELECT value FROM settings WHERE key = 'GOOGLE_CLIENT_SECRET'").fetchone()[0]
    assert stored and "segredo-123" not in stored  # criptografado
    # Salvar sem o secret mantém o que está guardado.
    assert admin.post("/api/admin/settings", json={"google_client_id": CLIENT_ID}).json()["google_secret_configured"] is True
    setting_set("GOOGLE_CLIENT_ID", "")
    setting_set("GOOGLE_CLIENT_SECRET", "")


@pytest.fixture
def google(monkeypatch, admin):
    """Google simulado (página de login, /token e tokeninfo).

    `google(email)` faz o caminho completo num navegador novo: clica no botão,
    "volta" do Google com um código e devolve (cliente, resposta da volta)."""
    setting_set("GOOGLE_CLIENT_ID", CLIENT_ID)
    setting_set("GOOGLE_CLIENT_SECRET", "segredo-teste")
    tokens: dict[str, str] = {}
    claims_for: dict[str, dict] = {}

    class FakeClient:
        async def post(self, url, data=None, **kwargs):
            if url == accounts.GOOGLE_TOKEN_URL:
                assert data["client_secret"] == "segredo-teste"
                assert data["redirect_uri"] == "http://testserver/api/auth/google/callback"
                id_token = tokens.get(data["code"])
                return httpx.Response(200, json={"id_token": id_token}) if id_token else httpx.Response(400, json={"error": "invalid_grant"})
            assert url == accounts.GOOGLE_TOKENINFO_URL
            claims = claims_for.get(data["id_token"])
            return httpx.Response(200, json=claims) if claims else httpx.Response(400, json={"error": "invalid_token"})

    monkeypatch.setattr(accounts, "get_http_client", lambda: FakeClient())

    def login(email, sub=None, client=None, state=None, **extra):
        client = client or TestClient(app)
        start = client.get("/api/auth/google/start", follow_redirects=False)
        assert start.status_code == 303
        params = parse_qs(urlparse(start.headers["location"]).query)
        code, id_token = uuid.uuid4().hex, uuid.uuid4().hex
        tokens[code] = id_token
        claims_for[id_token] = {
            "aud": CLIENT_ID, "iss": "https://accounts.google.com", "sub": sub or uuid.uuid4().hex,
            "email": email, "email_verified": "true", "exp": str(int(time.time()) + 600),
            "name": "Pessoa Google", "nonce": params["nonce"][0], **extra,
        }
        back = client.get(
            "/api/auth/google/callback",
            params={"code": code, "state": state or params["state"][0]},
            follow_redirects=False,
        )
        return client, back

    yield login
    setting_set("GOOGLE_CLIENT_ID", "")
    setting_set("GOOGLE_CLIENT_SECRET", "")


def _auth_error(response):
    assert response.status_code == 303
    query = parse_qs(urlparse(response.headers["location"]).query)
    return query.get("auth_error", [""])[0]


def test_botao_leva_ao_google(google):
    response = TestClient(app).get("/api/auth/google/start", follow_redirects=False)
    assert response.status_code == 303
    target = urlparse(response.headers["location"])
    params = parse_qs(target.query)
    assert target.netloc == "accounts.google.com"
    assert params["client_id"] == [CLIENT_ID] and params["hd"] == ["jdrel.com.br"]
    assert params["redirect_uri"] == ["http://testserver/api/auth/google/callback"]
    assert params["state"][0] and params["nonce"][0] and params["response_type"] == ["code"]
    assert "jdrel_oauth" in response.headers["set-cookie"] and "HttpOnly" in response.headers["set-cookie"]


def test_google_cria_conta_e_entra_de_novo(google):
    email = _email()
    sub = uuid.uuid4().hex
    client, back = google(email, sub)
    assert back.status_code == 303 and back.headers["location"] == "/"
    user = client.get("/api/me").json()["user"]
    assert user["email"] == email and user["role"] == "tecnico" and user["full_name"] == "Pessoa Google"

    client2, _ = google(email, sub)
    assert client2.get("/api/me").json()["user"]["id"] == user["id"]


def test_google_vincula_conta_existente(admin, tech, google):
    user, _ = tech
    email = next(u["email"] for u in admin.get("/api/admin/users").json()["items"] if u["id"] == user["id"])
    client, _ = google(email)
    assert client.get("/api/me").json()["user"]["id"] == user["id"]
    linked = next(u for u in admin.get("/api/admin/users").json()["items"] if u["id"] == user["id"])
    assert linked["google_linked"] is True


def test_google_toma_cadastro_nao_confirmado(mailbox, google):
    """Falha C1: quem pré-cadastrou o e-mail de um colega perde o acesso
    quando o dono de verdade entra pelo Google."""
    email = _email()
    assert _register(email, password="SenhaDoIntruso123").status_code == 200
    client, back = google(email)
    assert back.status_code == 303 and back.headers["location"] == "/"
    assert client.get("/api/me").json()["user"]["email"] == email
    # A senha do cadastro não confirmado deixou de valer; o link antigo também.
    assert TestClient(app).post("/api/login", json={"username": email, "password": "SenhaDoIntruso123"}).status_code == 401
    assert TestClient(app).post("/api/register/confirm", json={"token": _confirm_token(mailbox[-1])}).status_code == 400


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ({"email": "alguem@gmail.com"}, "google_domain"),
        ({"email_verified": "false"}, "google_domain"),
        ({"aud": "outro.apps.googleusercontent.com"}, "google_invalid"),
        ({"iss": "https://malicioso.com"}, "google_invalid"),
        ({"exp": "1"}, "google_invalid"),
        ({"nonce": "nonce-de-outro-login"}, "google_invalid"),
    ],
)
def test_google_recusa_token_invalido(google, extra, code):
    extra = dict(extra)
    email = extra.pop("email", _email())
    client, back = google(email, **extra)
    assert _auth_error(back) == code
    assert client.get("/api/me").status_code == 401


def test_google_volta_com_state_errado_ou_sem_cookie(google):
    _, back = google(_email(), state="state-falso")
    assert _auth_error(back) == "google_expired"
    # Outro navegador (sem o cookie do início do login).
    response = TestClient(app).get("/api/auth/google/callback", params={"code": "x", "state": "y"}, follow_redirects=False)
    assert _auth_error(response) == "google_expired"
    cancelled = TestClient(app).get("/api/auth/google/callback", params={"error": "access_denied"}, follow_redirects=False)
    assert _auth_error(cancelled) == "google_cancelled"


def test_google_conta_desativada(admin, tech, google):
    user, _ = tech
    email = next(u["email"] for u in admin.get("/api/admin/users").json()["items"] if u["id"] == user["id"])
    admin.patch(f"/api/admin/users/{user['id']}", json={"active": False})
    _, back = google(email)
    assert _auth_error(back) == "inactive"


def test_google_sem_configuracao(admin):
    setting_set("GOOGLE_CLIENT_ID", "")
    response = TestClient(app).get("/api/auth/google/start", follow_redirects=False)
    assert _auth_error(response) == "google_off"


# ------------------------------------------------------------
# Esqueci a senha
# ------------------------------------------------------------
@pytest.fixture
def mailbox(monkeypatch, admin):
    """Envio de e-mail simulado: guarda as mensagens em vez de enviar."""
    from jdrel.routes import auth as auth_routes

    for key, value in (("SMTP_USER", "naoresponda@jdrel.com.br"), ("SMTP_PASSWORD", "senha-de-app")):
        setting_set(key, value)
    sent: list[dict] = []
    monkeypatch.setattr(auth_routes, "send_mail", lambda to, subject, text, html=None: sent.append({"to": to, "text": text}))
    auth_routes._reset_requests.clear()
    yield sent
    auth_routes._reset_requests.clear()
    setting_set("SMTP_USER", "")
    setting_set("SMTP_PASSWORD", "")


def _reset_token(message):
    return parse_qs(urlparse(re.search(r"http\S+", message["text"]).group(0)).query)["reset"][0]


def test_esqueci_a_senha_completo(tech, mailbox):
    user, old_client = tech
    email = user["email"]
    other = TestClient(app).post("/api/password/forgot", json={"email": "ninguem@jdrel.com.br"})
    mine = TestClient(app).post("/api/password/forgot", json={"email": email.upper()})
    # A resposta não revela se o e-mail tem conta.
    assert other.json() == mine.json() and mine.status_code == 200
    assert [m["to"] for m in mailbox] == [email]
    assert "http://testserver/?reset=" in mailbox[0]["text"]

    token = _reset_token(mailbox[0])
    client = TestClient(app)
    reset = client.post("/api/password/reset", json={"token": token, "password": "NovaSenha123456"})
    assert reset.status_code == 200 and reset.json()["user"]["email"] == email
    assert client.get("/api/me").status_code == 200
    # Sessão antiga encerrada; senha nova vale; o link não funciona de novo.
    assert old_client.get("/api/me").status_code == 401
    assert new_client(email, "NovaSenha123456").get("/api/me").status_code == 200
    again = TestClient(app).post("/api/password/reset", json={"token": token, "password": "OutraSenha123456"})
    assert again.status_code == 400


def test_link_novo_invalida_o_anterior_e_vence(tech, mailbox):
    user, _ = tech
    TestClient(app).post("/api/password/forgot", json={"email": user["email"]})
    TestClient(app).post("/api/password/forgot", json={"email": user["email"]})
    first, second = (_reset_token(m) for m in mailbox)
    assert TestClient(app).post("/api/password/reset", json={"token": first, "password": "NovaSenha123456"}).status_code == 400

    with db() as conn:
        conn.execute("UPDATE password_resets SET expires_at = '2000-01-01T00:00:00+00:00' WHERE used_at IS NULL")
    assert TestClient(app).post("/api/password/reset", json={"token": second, "password": "NovaSenha123456"}).status_code == 400
    assert TestClient(app).post("/api/password/reset", json={"token": "x" * 40, "password": "NovaSenha123456"}).status_code == 400


def test_limite_de_pedidos_por_email(tech, mailbox):
    user, _ = tech
    for _ in range(5):
        assert TestClient(app).post("/api/password/forgot", json={"email": user["email"]}).status_code == 200
    assert len(mailbox) == 3  # depois do limite, responde igual mas não envia


def test_falha_no_envio_responde_igual(tech, mailbox, monkeypatch):
    from jdrel.routes import auth as auth_routes
    from jdrel.services.mailer import MailError

    def broken(*args, **kwargs):
        raise MailError("servidor recusou")

    monkeypatch.setattr(auth_routes, "send_mail", broken)
    user, _ = tech
    response = TestClient(app).post("/api/password/forgot", json={"email": user["email"]})
    assert response.status_code == 200 and "Se o e-mail estiver cadastrado" in response.json()["message"]


def test_esqueci_a_senha_sem_email_configurado(admin):
    setting_set("SMTP_PASSWORD", "")
    response = TestClient(app).post("/api/password/forgot", json={"email": "alguem@jdrel.com.br"})
    assert response.status_code == 503


def test_email_de_teste_no_painel(admin, monkeypatch):
    from jdrel.routes import admin_settings

    sent = []
    monkeypatch.setattr(admin_settings, "send_mail", lambda to, subject, text, html=None: sent.append(to))
    assert admin.post("/api/admin/settings/test-mail", json={"to": "eu@jdrel.com.br"}).status_code == 400  # sem configuração
    saved = admin.post("/api/admin/settings", json={"smtp_user": "naoresponda@jdrel.com.br", "smtp_password": "abcd efgh ijkl mnop"})
    assert saved.json()["smtp_password_configured"] is True and "abcd" not in saved.text
    assert admin.post("/api/admin/settings/test-mail", json={"to": "eu@jdrel.com.br"}).status_code == 200
    assert sent == ["eu@jdrel.com.br"]
    from jdrel.settings_store import setting_get
    assert setting_get("SMTP_PASSWORD") == "abcdefghijklmnop"  # sem os espaços da senha de app
    setting_set("SMTP_USER", "")
    setting_set("SMTP_PASSWORD", "")


def test_migracao_usa_usuario_com_cara_de_email_como_email():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE users (id TEXT, username TEXT, created_at TEXT)")
    conn.executemany(
        "INSERT INTO users VALUES (?,?,?)",
        [("1", "Ana@JDREL.com.br", "1"), ("2", "joao.silva", "2"), ("3", "ana@jdrel.com.br", "3")],
    )
    _migration_10_user_email(conn)
    emails = dict(conn.execute("SELECT id, email FROM users").fetchall())
    assert emails == {"1": "ana@jdrel.com.br", "2": None, "3": None}


def test_painel_mostra_cadastro_aguardando_confirmacao(admin, mailbox):
    email = _email()
    _register(email)
    listed = next(u for u in admin.get("/api/admin/users").json()["items"] if u["email"] == email)
    assert listed["email_verified"] is False
    TestClient(app).post("/api/register/confirm", json={"token": _confirm_token(mailbox[-1])})
    listed = next(u for u in admin.get("/api/admin/users").json()["items"] if u["email"] == email)
    assert listed["email_verified"] is True
