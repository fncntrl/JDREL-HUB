"""Painel do administrador: usuários, perfis, filas e permissões."""


def test_tecnico_nao_acessa_o_painel(tech):
    _, client = tech
    for method, url in [
        ("get", "/api/admin/users"),
        ("get", "/api/admin/settings"),
        ("get", "/api/admin/queues"),
        ("get", "/api/admin/profiles"),
        ("get", "/api/admin/central/modules"),
        ("post", "/api/admin/central/modules/14/import"),
    ]:
        assert getattr(client, method)(url).status_code == 403, url


def test_criar_editar_usuario_com_filas(admin):
    queue = admin.post("/api/admin/queues", json={"name": "Fila Folha Teste"}).json()
    created = admin.post(
        "/api/admin/users/create",
        json={"email": "Joao.Teste@jdrel.com.br", "full_name": "João Teste", "password": "SenhaJoao12345", "queue_ids": [queue["id"]]},
    )
    assert created.status_code == 200, created.text
    user_id = created.json()["id"]

    users = admin.get("/api/admin/users").json()["items"]
    joao = next(u for u in users if u["id"] == user_id)
    assert joao["full_name"] == "João Teste"
    assert joao["email"] == "joao.teste@jdrel.com.br" and joao["username"] == "joao.teste@jdrel.com.br"
    assert [q["id"] for q in joao["queues"]] == [queue["id"]]

    assert admin.patch(f"/api/admin/users/{user_id}", json={"queue_ids": [], "full_name": "João T."}).status_code == 200
    joao = next(u for u in admin.get("/api/admin/users").json()["items"] if u["id"] == user_id)
    assert joao["queues"] == [] and joao["full_name"] == "João T."

    duplicate = admin.post("/api/admin/users/create", json={"email": "joao.teste@jdrel.com.br", "password": "SenhaJoao12345"})
    assert duplicate.status_code == 409


def test_senha_curta_e_nome_invalido(admin):
    short = admin.post("/api/admin/users/create", json={"username": "curta", "password": "123"})
    assert short.status_code == 422
    bad = admin.post("/api/admin/users/create", json={"username": "nome com espaço", "password": "SenhaValida12345"})
    assert bad.status_code == 400


def test_admin_nao_rebaixa_nem_desativa_a_si_mesmo(admin):
    me = admin.get("/api/me").json()["user"]
    assert admin.patch(f"/api/admin/users/{me['id']}", json={"profile_id": "tecnico"}).status_code == 400
    assert admin.patch(f"/api/admin/users/{me['id']}", json={"active": False}).status_code == 400


def test_perfis_personalizados(admin, make_user):
    profile = admin.post("/api/admin/profiles", json={"name": "Supervisor Teste", "access": "admin"}).json()
    user, client = make_user(profile_id=profile["id"])
    # Perfil com acesso de administrador abre o painel.
    assert client.get("/api/admin/users").status_code == 200

    # Mudar o nível do perfil muda o acesso de quem o usa.
    assert admin.put(f"/api/admin/profiles/{profile['id']}", json={"name": "Supervisor Teste", "access": "tecnico"}).status_code == 200
    assert client.get("/api/admin/users").status_code == 403

    # Excluir o perfil move os usuários para o perfil padrão do mesmo nível.
    assert admin.delete(f"/api/admin/profiles/{profile['id']}").status_code == 200
    moved = next(u for u in admin.get("/api/admin/users").json()["items"] if u["id"] == user["id"])
    assert moved["profile_id"] == "tecnico"

    # Perfis padrão não mudam de nível nem são excluídos.
    assert admin.put("/api/admin/profiles/admin", json={"name": "Administrador", "access": "tecnico"}).status_code == 400
    assert admin.delete("/api/admin/profiles/tecnico").status_code == 400


def test_filas_criar_renomear_excluir(admin):
    queue = admin.post("/api/admin/queues", json={"name": "Fila Temporária"}).json()
    assert admin.put(f"/api/admin/queues/{queue['id']}", json={"name": "Fila Renomeada"}).status_code == 200
    names = [q["name"] for q in admin.get("/api/admin/queues").json()["items"]]
    assert "Fila Renomeada" in names
    assert admin.delete(f"/api/admin/queues/{queue['id']}").status_code == 200
    assert admin.delete(f"/api/admin/queues/{queue['id']}").status_code == 404


def test_excluir_usuario_mantem_atendimentos(admin, make_user, attendance):
    from fastapi.testclient import TestClient

    from conftest import PASSWORD
    from jdrel.main import app

    user, client = make_user()
    admin.patch(f"/api/admin/users/{user['id']}", json={"full_name": "Carla Excluída"})
    attendance_id = attendance(client=client)

    response = admin.delete(f"/api/admin/users/{user['id']}")
    assert response.status_code == 200 and response.json()["attendances_kept"] == 1

    # Sai da lista, perde a sessão e não entra mais.
    assert all(u["id"] != user["id"] for u in admin.get("/api/admin/users").json()["items"])
    assert client.get("/api/me").status_code == 401
    login = TestClient(app).post("/api/login", json={"username": user["email"], "password": PASSWORD})
    assert login.status_code == 401

    # O atendimento continua no histórico, com o nome marcado como excluído.
    item = next(i for i in admin.get("/api/attendances").json()["items"] if i["id"] == attendance_id)
    assert item["username"] == "Carla Excluída (excluído)"
    assert admin.get(f"/api/attendances/{attendance_id}").status_code == 200

    # O e-mail fica livre para um novo cadastro; excluir de novo dá 404.
    again = admin.post("/api/admin/users/create", json={"email": user["email"], "password": PASSWORD})
    assert again.status_code == 200
    assert admin.delete(f"/api/admin/users/{user['id']}").status_code == 404
    assert admin.patch(f"/api/admin/users/{user['id']}", json={"full_name": "x"}).status_code == 404


def test_excluir_usuario_regras(admin, tech):
    me = admin.get("/api/me").json()["user"]
    assert admin.delete(f"/api/admin/users/{me['id']}").status_code == 400
    _, tech_client = tech
    assert tech_client.delete(f"/api/admin/users/{me['id']}").status_code == 403
    assert admin.delete("/api/admin/users/nao-existe").status_code == 404
