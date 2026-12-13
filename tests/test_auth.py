"""Login, sessão, bloqueio por tentativas e presença."""

from fastapi.testclient import TestClient

from conftest import ADMIN, PASSWORD, new_client
from jdrel.database import init_db
from jdrel.main import app


def test_login_e_logout(admin):
    client = TestClient(app)
    assert client.get("/api/me").status_code == 401

    response = client.post("/api/login", json=ADMIN)
    assert response.status_code == 200
    assert response.json()["user"]["role"] == "admin"
    assert client.get("/api/me").status_code == 200

    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/me").status_code == 401


def test_senha_errada(admin):
    client = TestClient(app)
    response = client.post("/api/login", json={"username": ADMIN["username"], "password": "errada-errada"})
    assert response.status_code == 401
    # Usuário inexistente recebe exatamente a mesma resposta.
    other = client.post("/api/login", json={"username": "nao_existe_xyz", "password": "errada-errada"})
    assert other.status_code == 401
    assert other.json() == response.json()


def test_bloqueio_apos_muitas_tentativas(admin):
    client = TestClient(app)
    for _ in range(8):
        assert client.post("/api/login", json={"username": "alvo", "password": "x" * 10}).status_code == 401
    assert client.post("/api/login", json={"username": "alvo", "password": "x" * 10}).status_code == 429


def test_usuario_inativo_nao_entra_e_perde_a_sessao(admin, tech):
    user, client = tech
    assert client.get("/api/me").status_code == 200

    response = admin.patch(f"/api/admin/users/{user['id']}", json={"active": False})
    assert response.status_code == 200, response.text

    assert client.get("/api/me").status_code == 401
    retry = TestClient(app).post("/api/login", json={"username": user["username"], "password": PASSWORD})
    assert retry.status_code == 401


def test_reiniciar_o_servidor_nao_desloga_o_admin(admin):
    """O admin do .env não pode perder a sessão a cada reinício (--reload/deploy)."""
    client = new_client(ADMIN["username"], ADMIN["password"])
    assert client.get("/api/me").status_code == 200

    init_db()  # o mesmo que acontece quando o servidor reinicia

    assert client.get("/api/me").status_code == 200


def test_trocar_a_senha_do_env_desloga_e_vale_a_nova(admin, monkeypatch):
    client = new_client(ADMIN["username"], ADMIN["password"])

    monkeypatch.setenv("ADMIN_PASSWORD", "OutraSenhaAdmin456")
    init_db()
    assert client.get("/api/me").status_code == 401
    new_client(ADMIN["username"], "OutraSenhaAdmin456")

    # Volta a senha original para os outros testes.
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN["password"])
    init_db()
    relogin = admin.post("/api/login", json=ADMIN)
    assert relogin.status_code == 200


def test_presenca(admin, tech):
    user, client = tech
    assert client.post("/api/presence", json={"tab_id": "aba-tecnico-1", "online": True}).status_code == 200

    users = admin.get("/api/admin/users").json()["items"]
    assert next(u for u in users if u["id"] == user["id"])["online"] is True

    client.post("/api/presence", json={"tab_id": "aba-tecnico-1", "online": False})
    users = admin.get("/api/admin/users").json()["items"]
    assert next(u for u in users if u["id"] == user["id"])["online"] is False


def test_presenca_recusa_id_de_aba_invalido(admin):
    assert admin.post("/api/presence", json={"tab_id": "curto"}).status_code == 422
    assert admin.post("/api/presence", json={"tab_id": "<script>alert(1)</script>"}).status_code == 422
