"""Auditoria de segurança (SEGURANCA.md): um teste por falha corrigida.

C1 (cadastro sem confirmação) e A1 (upload de HTML) estão em
test_accounts.py e test_attendances.py; aqui ficam as demais.
"""

import base64
import hashlib
import os
import sqlite3
import subprocess
import sys
import uuid
from collections import namedtuple
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jdrel import database, main
from jdrel.database import _migration_13_email_verification, db, env_admin_password
from jdrel.main import app
from jdrel.routes import capture
from jdrel.security import hash_password, password_needs_rehash, verify_password
from jdrel.settings_store import setting_set

from conftest import ADMIN, PASSWORD, ROOT, new_client


def _login(username, password, ip):
    """Login vindo de um IP, como o proxy do Railway entrega: X-Real-IP com o
    IP do cliente e X-Forwarded-For = [cliente, proxy interno]."""
    return TestClient(app).post(
        "/api/login",
        json={"username": username, "password": password},
        headers={"X-Real-IP": ip, "X-Forwarded-For": f"{ip}, 100.64.0.2"},
    )


# ------------------------------------------------------------
# M1: IP falsificável pelo X-Forwarded-For
# ------------------------------------------------------------
def test_inventar_ip_no_x_forwarded_for_nao_burla_o_limite(admin):
    """Cada tentativa manda um X-Forwarded-For inventado diferente; vale o
    X-Real-IP (gravado pelo proxy), então o limite continua contando."""
    for _ in range(8):
        response = TestClient(app).post(
            "/api/login",
            json={"username": "alvo_m1", "password": "x" * 12},
            headers={"X-Real-IP": "203.0.113.7", "X-Forwarded-For": f"10.{uuid.uuid4().int % 250}.0.1, 100.64.0.2"},
        )
        assert response.status_code == 401
    assert _login("alvo_m1", "x" * 12, "203.0.113.7").status_code == 429


def test_proxy_igual_para_todos_nao_mistura_os_usuarios(admin):
    """O último endereço do X-Forwarded-For é o proxy do Railway, o mesmo para
    todo mundo: os erros de um IP não podem bloquear quem está em outro."""
    for index in range(30):
        assert _login(f"m1_{index}@jdrel.com.br", "x" * 12, "198.51.100.77").status_code == 401
    assert _login("m1_x@jdrel.com.br", "x" * 12, "198.51.100.77").status_code == 429
    # Outra pessoa, atrás do mesmo proxy, ainda consegue tentar.
    assert _login(ADMIN["username"], ADMIN["password"], "192.0.2.55").status_code == 200


# ------------------------------------------------------------
# B4: travar o login do administrador
# ------------------------------------------------------------
def test_errar_a_senha_do_admin_nao_trava_o_admin_de_verdade(admin):
    for _ in range(8):
        assert _login(ADMIN["username"], "senha-errada-123", "198.51.100.66").status_code == 401
    # Quem está errando fica bloqueado...
    assert _login(ADMIN["username"], ADMIN["password"], "198.51.100.66").status_code == 429
    # ...mas o administrador, de outro lugar, entra normalmente.
    assert _login(ADMIN["username"], ADMIN["password"], "192.0.2.10").status_code == 200


def test_mesmo_ip_tentando_varias_contas_e_bloqueado(admin):
    for index in range(30):
        assert _login(f"conta_{index}@jdrel.com.br", "x" * 12, "198.51.100.99").status_code == 401
    assert _login("outra@jdrel.com.br", "x" * 12, "198.51.100.99").status_code == 429


# ------------------------------------------------------------
# M2: senha do administrador sem exigência mínima
# ------------------------------------------------------------
def test_senha_curta_do_admin_e_recusada_em_producao(admin, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ADMIN_PASSWORD", "abc12345")
    assert env_admin_password() == ""

    # Reiniciar o servidor com a senha fraca não troca a senha do admin.
    monkeypatch.setenv("ADMIN_USERNAME", ADMIN["username"])
    database.init_db()
    assert _login(ADMIN["username"], "abc12345", "192.0.2.20").status_code == 401
    assert _login(ADMIN["username"], ADMIN["password"], "192.0.2.20").status_code == 200

    monkeypatch.setenv("ADMIN_PASSWORD", "uma-senha-bem-longa-2026")
    assert env_admin_password() == "uma-senha-bem-longa-2026"
    # Fora de produção (desenvolvimento local), continua aceitando.
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("ADMIN_PASSWORD", "abc")
    assert env_admin_password() == "abc"


# ------------------------------------------------------------
# M3: abuso de disco, memória e Gemini
# ------------------------------------------------------------
def test_requisicao_grande_demais_e_recusada_antes_de_ler(admin, monkeypatch):
    monkeypatch.setattr(main, "MAX_REQUEST_BYTES", 1000)
    response = admin.post("/api/attendances", content=b"x" * 2000, headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_gravacao_recusada_quando_o_disco_esta_cheio(admin, attendance, monkeypatch):
    attendance_id = attendance()
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(capture.shutil, "disk_usage", lambda _: Usage(10, 10, 50 * 1024 * 1024))
    response = admin.post(
        f"/api/attendances/{attendance_id}/files/screen_recording",
        files={"file": ("tela.webm", b"\x1aE\xdf\xa3" + b"v" * 100, "video/webm")},
    )
    assert response.status_code == 507

    # Com espaço, mas a gravação maior que o que sobra: para no meio, sem deixar arquivo.
    monkeypatch.setattr(capture.shutil, "disk_usage", lambda _: Usage(10, 10, 100 * 1024 * 1024 + 50))
    response = admin.post(
        f"/api/attendances/{attendance_id}/files/screen_recording",
        files={"file": ("tela.webm", b"\x1aE\xdf\xa3" + b"v" * 100, "video/webm")},
    )
    assert response.status_code == 507
    assert not list((capture.STORAGE_DIR / attendance_id).glob("screen_recording.*"))


def test_limite_de_chamadas_a_ia_por_usuario(attendance, make_user):
    _, tech = make_user()
    attendance_id = attendance(client=tech)
    for _ in range(40):
        # Sem chave do Gemini nos testes: 503, mas a chamada conta.
        assert tech.post(f"/api/attendances/{attendance_id}/live-token").status_code == 503
    assert tech.post(f"/api/attendances/{attendance_id}/live-token").status_code == 429
    assert tech.post(f"/api/attendances/{attendance_id}/analyze", json={}).status_code == 429


# ------------------------------------------------------------
# M4: "Esqueci a senha" (tempo de resposta e link pelo Host)
# ------------------------------------------------------------
@pytest.fixture
def smtp(monkeypatch, admin):
    from jdrel.routes import auth as auth_routes

    setting_set("SMTP_USER", "naoresponda@jdrel.com.br")
    setting_set("SMTP_PASSWORD", "senha-de-app")
    sent = []
    monkeypatch.setattr(auth_routes, "send_mail", lambda to, subject, text, html=None: sent.append(text))
    auth_routes._reset_requests.clear()
    yield sent
    auth_routes._reset_requests.clear()
    setting_set("SMTP_USER", "")
    setting_set("SMTP_PASSWORD", "")


def test_link_de_email_nao_usa_o_host_da_requisicao_em_producao(tech, smtp, monkeypatch):
    user, _ = tech
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("APP_PUBLIC_URL", raising=False)
    evil = {"Host": "site-do-atacante.com"}
    response = TestClient(app).post("/api/password/forgot", json={"email": user["email"]}, headers=evil)
    assert response.status_code == 503 and not smtp

    monkeypatch.setenv("APP_PUBLIC_URL", "https://jdrel.up.railway.app")
    response = TestClient(app).post("/api/password/forgot", json={"email": user["email"]}, headers=evil)
    assert response.status_code == 200
    assert "https://jdrel.up.railway.app/?reset=" in smtp[0] and "atacante" not in smtp[0]


def test_email_de_nova_senha_e_enviado_depois_da_resposta(tech, smtp, monkeypatch):
    """O SMTP roda em segundo plano: o tempo de resposta é igual com ou sem conta."""
    from jdrel.routes import auth as auth_routes

    user, _ = tech
    calls = []
    monkeypatch.setattr(
        auth_routes.BackgroundTasks, "add_task", lambda self, fn, *args, **kw: calls.append(fn.__name__)
    )
    response = TestClient(app).post("/api/password/forgot", json={"email": user["email"]})
    assert response.status_code == 200 and calls == ["_send_reset_mail"] and not smtp


# ------------------------------------------------------------
# B1, B2, B6: cabeçalhos, documentação da API e versão
# ------------------------------------------------------------
def test_pagina_tem_content_security_policy(admin):
    csp = TestClient(app).get("/").headers["content-security-policy"]
    assert "script-src 'self' blob:" in csp and "object-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "default-src 'self'" in TestClient(app).get("/api/health").headers["content-security-policy"]


def test_documentacao_da_api_fechada_em_producao(tmp_path):
    env = {
        **os.environ,
        "APP_ENV": "production",
        "APP_DATA_DIR": str(tmp_path / "data"),
        "APP_STORAGE_DIR": str(tmp_path / "storage"),
    }
    code = "import jdrel.main as m; print(m.app.docs_url, m.app.redoc_url, m.app.openapi_url)"
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert result.stdout.strip().splitlines()[-1] == "None None None", result.stderr


def test_health_nao_mostra_a_versao():
    assert TestClient(app).get("/api/health").json() == {"ok": True, "service": "jdrel-suporte-ia"}


# ------------------------------------------------------------
# B5: PBKDF2 com 600 mil iterações (hash antigo refeito no login)
# ------------------------------------------------------------
def _legacy_hash(password):
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def test_hash_novo_e_antigo(make_user):
    stored = hash_password("SenhaNova12345")
    assert stored.startswith("pbkdf2_sha256$600000$") and verify_password("SenhaNova12345", stored)
    assert not password_needs_rehash(stored)
    # Número de iterações adulterado não é aceito (travaria o servidor).
    assert not verify_password("SenhaNova12345", stored.replace("$600000$", "$999999999$"))

    user, _ = make_user()
    with db() as conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (_legacy_hash(PASSWORD), user["id"]))
    assert new_client(user["email"]).get("/api/me").status_code == 200
    with db() as conn:
        rehashed = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user["id"],)).fetchone()[0]
    assert rehashed.startswith("pbkdf2_sha256$600000$") and verify_password(PASSWORD, rehashed)


# ------------------------------------------------------------
# C1: migração — contas que já existiam continuam entrando
# ------------------------------------------------------------
def test_migracao_mantem_contas_existentes_confirmadas():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO users VALUES ('antigo')")
    _migration_13_email_verification(conn)
    assert conn.execute("SELECT email_verified FROM users").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM email_verifications").fetchone()[0] == 0


def test_arquivo_de_dependencias_com_versoes_exatas():
    lines = [
        line.strip()
        for line in Path(ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines and all("==" in line for line in lines)
