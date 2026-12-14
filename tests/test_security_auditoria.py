"""Auditoria com ataque local (SEGURANCA-AUDITORIA.md): um teste por falha corrigida."""

import hashlib
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from jdrel import security
from jdrel.database import admin_password_strong, db, env_admin_password, purge_stale_registrations
from jdrel.main import app
from jdrel.services.mailer import mask_email

from conftest import ADMIN, PASSWORD


def _login(username, password, ip):
    return TestClient(app).post(
        "/api/login",
        json={"username": username, "password": password},
        headers={"X-Real-IP": ip, "X-Forwarded-For": f"{ip}, 100.64.0.2"},
    )


# ------------------------------------------------------------
# M1: senha do administrador fraca ou previsível
# ------------------------------------------------------------
@pytest.mark.parametrize(
    ("password", "ok"),
    [
        ("empresateste2026", False),  # palavra + ano: só 2 tipos de caractere
        ("teamo", False),
        ("Abcdefghijk1", True),  # 12 com 3 tipos (maiúscula, minúscula, número)
        ("Jdrel#Hub2026", True),  # 13, 4 tipos
        ("uma frase longa e facil de lembrar", True),  # 20+
        ("x9Q-curta", False),  # 4 tipos, mas curta
    ],
)
def test_regra_de_senha_do_admin_em_producao(password, ok):
    assert admin_password_strong(password) is ok


def test_senha_palavra_mais_ano_e_ignorada_em_producao(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ADMIN_PASSWORD", "empresateste2026")
    assert env_admin_password() == ""
    monkeypatch.setenv("ADMIN_PASSWORD", "Jdrel#Hub2026")
    assert env_admin_password() == "Jdrel#Hub2026"


# ------------------------------------------------------------
# M2: travar o login do dono errando a senha dele de vários IPs
# ------------------------------------------------------------
def test_dono_entra_de_ip_conhecido_mesmo_com_a_conta_travada(admin, make_user):
    user, _ = make_user()
    email = user["email"]
    # O dono já entrou antes a partir do IP do escritório.
    assert _login(email, PASSWORD, "192.0.2.50").status_code == 200

    # Atacante erra a senha de propósito a partir de vários IPs até travar a conta.
    for index in range(50):
        _login(email, "senha-errada-123", f"203.0.113.{index}")
    assert _login(email, "senha-errada-123", "203.0.113.200").status_code == 429

    # Senha certa vinda de um IP novo continua bloqueada (o atacante não
    # descobre se acertou: mesma resposta 429)...
    assert _login(email, PASSWORD, "198.51.100.77").status_code == 429
    # ...mas o dono, do IP de sempre, entra.
    assert _login(email, PASSWORD, "192.0.2.50").status_code == 200
    # Senha errada do IP conhecido também não passa.
    assert _login(email, "senha-errada-123", "192.0.2.50").status_code == 429


def test_ip_conhecido_fica_guardado_so_como_hash(admin, make_user):
    user, _ = make_user()
    _login(user["email"], PASSWORD, "192.0.2.99")
    with db() as conn:
        stored = [row[0] for row in conn.execute("SELECT ip_hash FROM login_known_ips WHERE user_id = ?", (user["id"],))]
    assert stored and all("192.0.2.99" not in value for value in stored)


# ------------------------------------------------------------
# M3: IP real atrás do proxy do Railway (X-Real-IP)
# ------------------------------------------------------------
def test_ip_do_cliente_vem_do_x_real_ip():
    from starlette.requests import Request
    from jdrel.deps import client_ip

    def req(headers, client=("10.0.0.9", 1234)):
        raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        return Request({"type": "http", "headers": raw, "client": client})

    railway = {"X-Real-IP": "187.0.2.10", "X-Forwarded-For": "187.0.2.10, 46.151.0.1"}
    assert client_ip(req(railway)) == "187.0.2.10"
    # Sem proxy (site local): vale a conexão; o X-Forwarded-For não é usado.
    assert client_ip(req({"X-Forwarded-For": "9.9.9.9"})) == "10.0.0.9"
    assert client_ip(req({}, client=None)) == "?"


# ------------------------------------------------------------
# B1: o cadastro não revela se o e-mail já tem conta
# ------------------------------------------------------------
def test_cadastro_responde_igual_para_email_existente(admin, make_user, monkeypatch):
    from jdrel.routes import auth as auth_routes
    from jdrel.settings_store import setting_set

    setting_set("SMTP_USER", "naoresponda@jdrel.com.br")
    setting_set("SMTP_PASSWORD", "senha-de-app")
    sent = []
    monkeypatch.setattr(auth_routes, "send_mail", lambda to, subject, text, html=None: sent.append((to, subject)))
    auth_routes._reset_requests.clear()
    try:
        user, _ = make_user()
        novo = f"novo_{uuid.uuid4().hex[:6]}@jdrel.com.br"
        body = {"full_name": "Alguém", "password": "SenhaQualquer123"}
        existing = TestClient(app).post("/api/register", json={**body, "email": user["email"]})
        new = TestClient(app).post("/api/register", json={**body, "email": novo})
        assert existing.status_code == new.status_code == 200
        assert existing.json()["message"].replace(user["email"], "X") == new.json()["message"].replace(novo, "X")
        assert sent[0] == (user["email"], "JDREL HUB · Você já tem uma conta")
        assert sent[1] == (novo, "JDREL HUB · Confirme o seu e-mail")

        # Conta desativada: mesma resposta, nenhum e-mail.
        admin.patch(f"/api/admin/users/{user['id']}", json={"active": False})
        sent.clear()
        auth_routes._reset_requests.clear()
        disabled = TestClient(app).post("/api/register", json={**body, "email": user["email"]})
        assert disabled.status_code == 200 and not sent
    finally:
        auth_routes._reset_requests.clear()
        setting_set("SMTP_USER", "")
        setting_set("SMTP_PASSWORD", "")


# ------------------------------------------------------------
# B2: o tempo do login não revela se a conta existe (hash antigo)
# ------------------------------------------------------------
def test_hash_antigo_custa_o_mesmo_que_o_atual(monkeypatch):
    legacy = "pbkdf2_sha256$" + security.base64.b64encode(b"s" * 16).decode() + "$" + security.base64.b64encode(
        hashlib.pbkdf2_hmac("sha256", b"SenhaAntiga123", b"s" * 16, 310_000)
    ).decode()
    current = security.hash_password("SenhaAtual12345")
    used = []
    real = hashlib.pbkdf2_hmac

    def counting(name, password, salt, iterations):
        used.append(iterations)
        return real(name, password, salt, iterations)

    monkeypatch.setattr(security.hashlib, "pbkdf2_hmac", counting)
    assert security.verify_password("SenhaAntiga123", legacy)
    legacy_cost = sum(used)
    used.clear()
    assert not security.verify_password("errada", current)
    assert legacy_cost == sum(used) == security.PBKDF2_ITERATIONS


# ------------------------------------------------------------
# B3: cadastros falsos não confirmados não se acumulam
# ------------------------------------------------------------
def test_cadastro_e_desfeito_se_o_email_nao_sai(admin, monkeypatch):
    from jdrel.routes import auth as auth_routes
    from jdrel.services.mailer import MailError
    from jdrel.settings_store import setting_set

    setting_set("SMTP_USER", "naoresponda@jdrel.com.br")
    setting_set("SMTP_PASSWORD", "senha-de-app")

    def broken(*args, **kwargs):
        raise MailError("sem rede")

    monkeypatch.setattr(auth_routes, "send_mail", broken)
    auth_routes._reset_requests.clear()
    try:
        email = f"falha_{uuid.uuid4().hex[:6]}@jdrel.com.br"
        response = TestClient(app).post("/api/register", json={"full_name": "Fulano", "email": email, "password": "SenhaQualquer123"})
        assert response.status_code == 502
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM users WHERE email = ?", (email,)).fetchone()[0] == 0
    finally:
        auth_routes._reset_requests.clear()
        setting_set("SMTP_USER", "")
        setting_set("SMTP_PASSWORD", "")


def test_cadastro_pendente_antigo_e_apagado(admin, make_user):
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    recent = datetime.now(timezone.utc).isoformat()
    ids = {name: str(uuid.uuid4()) for name in ("antigo", "recente")}
    confirmed, _ = make_user()
    with db() as conn:
        for name, created in (("antigo", old), ("recente", recent)):
            email = f"pendente_{uuid.uuid4().hex[:6]}@jdrel.com.br"
            conn.execute(
                "INSERT INTO users(id, username, email, password_hash, role, profile_id, created_at, email_verified) VALUES (?,?,?,?,'tecnico','tecnico',?,0)",
                (ids[name], email, email, "x", created),
            )
        conn.execute("UPDATE users SET created_at = ? WHERE id = ?", (old, confirmed["id"]))
        purge_stale_registrations(conn)
        remaining = {row[0] for row in conn.execute("SELECT id FROM users")}
    assert ids["antigo"] not in remaining
    assert ids["recente"] in remaining and confirmed["id"] in remaining  # confirmado nunca é apagado


# ------------------------------------------------------------
# B4: o e-mail do destinatário não vai inteiro para o log
# ------------------------------------------------------------
def test_email_mascarado_no_log(caplog, monkeypatch):
    from jdrel.services import mailer

    monkeypatch.setattr(mailer, "gmail_connected", lambda: False)
    monkeypatch.setattr(mailer, "smtp_configured", lambda: True)
    monkeypatch.setattr(mailer, "smtp_settings", lambda: {"host": "127.0.0.1", "port": "1", "user": "a@b.c", "password": "x", "from": "a@b.c"})
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"), pytest.raises(mailer.MailError):
        mailer.send_mail("gustavo.teste@jdrel.com.br", "Assunto", "Corpo")
    text = " ".join(record.getMessage() for record in caplog.records)
    assert "gustavo.teste@jdrel.com.br" not in text and mask_email("gustavo.teste@jdrel.com.br") in text
    assert mask_email("gustavo.teste@jdrel.com.br") == "gu***@jdrel.com.br"


def test_admin_continua_entrando(admin):
    """Sanidade: nada disso atrapalha o login normal do administrador."""
    assert _login(ADMIN["username"], ADMIN["password"], "192.0.2.1").status_code == 200
