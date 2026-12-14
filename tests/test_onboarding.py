"""Boas-vindas do primeiro acesso: conta nova vê como usar o site e escolhe a
fila; quem já usava o site não é incomodado; a escolha da própria fila só vale
uma vez (depois, quem muda é o administrador)."""

import sqlite3
import uuid

from jdrel.database import _migration_15_onboarding


def _fila(admin, nome=None):
    nome = nome or f"Fila {uuid.uuid4().hex[:6]}"
    response = admin.post("/api/admin/queues", json={"name": nome})
    assert response.status_code == 200, response.text
    return response.json()["id"], nome


def test_admin_existente_nao_ve_boas_vindas(admin):
    assert admin.get("/api/me").json()["user"]["needs_onboarding"] is False


def test_conta_nova_escolhe_a_fila(admin, make_user):
    fila_id, nome = _fila(admin)
    outra_id, _ = _fila(admin)
    user, client = make_user()

    assert client.get("/api/me").json()["user"]["needs_onboarding"] is True
    # A resposta do login já avisa, para a janela abrir logo depois de entrar.
    from fastapi.testclient import TestClient
    from jdrel.main import app
    from tests.conftest import PASSWORD
    login = TestClient(app).post("/api/login", json={"username": user["email"], "password": PASSWORD})
    assert login.json()["user"]["needs_onboarding"] is True
    data = client.get("/api/onboarding").json()
    assert data["needs_onboarding"] and {fila_id, outra_id} <= {q["id"] for q in data["queues"]}

    # Com filas cadastradas, escolher pelo menos uma é obrigatório.
    assert client.post("/api/onboarding", json={"queue_ids": []}).status_code == 400
    assert client.post("/api/onboarding", json={"queue_ids": ["nao-existe"]}).status_code == 400
    assert client.get("/api/me").json()["user"]["needs_onboarding"] is True

    done = client.post("/api/onboarding", json={"queue_ids": [fila_id]})
    assert done.status_code == 200 and done.json()["queues"] == [nome]
    assert client.get("/api/me").json()["user"]["needs_onboarding"] is False

    listed = next(u for u in admin.get("/api/admin/users").json()["items"] if u["id"] == user["id"])
    assert [q["id"] for q in listed["queues"]] == [fila_id]

    # Depois de concluir, o próprio usuário não troca mais de fila.
    assert client.post("/api/onboarding", json={"queue_ids": [outra_id]}).status_code == 409
    listed = next(u for u in admin.get("/api/admin/users").json()["items"] if u["id"] == user["id"])
    assert [q["id"] for q in listed["queues"]] == [fila_id]


def test_fila_escolhida_pelo_admin_vem_marcada(admin, make_user):
    fila_id, _ = _fila(admin)
    _, client = make_user(queue_ids=[fila_id])
    assert client.get("/api/onboarding").json()["selected"] == [fila_id]


def test_sem_login_nao_acessa():
    from fastapi.testclient import TestClient
    from jdrel.main import app

    anon = TestClient(app)
    assert anon.get("/api/onboarding").status_code == 401
    assert anon.post("/api/onboarding", json={"queue_ids": []}).status_code == 401


def test_migracao_marca_quem_ja_usava_o_site():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
    conn.execute("INSERT INTO users VALUES ('antigo', '2026-12-01T10:00:00+00:00')")
    _migration_15_onboarding(conn)
    assert conn.execute("SELECT onboarded_at FROM users").fetchone()[0] == "2026-12-01T10:00:00+00:00"
    conn.execute("INSERT INTO users(id, created_at) VALUES ('novo', '2026-12-14T10:00:00+00:00')")
    assert conn.execute("SELECT onboarded_at FROM users WHERE id = 'novo'").fetchone()[0] is None
