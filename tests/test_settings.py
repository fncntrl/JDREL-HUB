"""Configurações: o que o administrador salva no painel é o que o site usa."""

from jdrel.services.gemini import gemini_model


def test_modelo_do_painel_vence_o_env(admin, monkeypatch):
    # O .env define um modelo; o administrador escolhe outro no painel.
    monkeypatch.setenv("GEMINI_MODEL", "modelo-do-env")
    response = admin.post("/api/admin/settings", json={"gemini_model": "modelo-do-painel"})
    assert response.status_code == 200, response.text

    assert gemini_model() == "modelo-do-painel"
    assert admin.get("/api/admin/settings").json()["gemini_model"] == "modelo-do-painel"


def test_env_vale_quando_o_painel_nao_definiu(admin, monkeypatch):
    from jdrel.settings_store import effective_setting

    monkeypatch.setenv("CHAVE_SO_NO_ENV", "valor-do-env")
    assert effective_setting("CHAVE_SO_NO_ENV", "CHAVE_SO_NO_ENV", "padrao") == "valor-do-env"
    monkeypatch.delenv("CHAVE_SO_NO_ENV")
    assert effective_setting("CHAVE_SO_NO_ENV", "CHAVE_SO_NO_ENV", "padrao") == "padrao"


def test_salvar_e_ler_configuracoes(admin):
    response = admin.post(
        "/api/admin/settings",
        json={"gemini_model": "gemini-3.5-flash-lite", "central_auto_search": False, "central_local_first": True},
    )
    assert response.status_code == 200, response.text

    data = admin.get("/api/admin/settings").json()
    assert data["gemini_model"] == "gemini-3.5-flash-lite"
    assert data["central_auto_search"] is False
    assert data["central_local_first"] is True

    admin.post("/api/admin/settings", json={"central_auto_search": True})
    assert admin.get("/api/admin/settings").json()["central_auto_search"] is True


def test_chave_de_api_fica_criptografada_no_banco(admin):
    from jdrel.database import db

    response = admin.post("/api/admin/settings", json={"gemini_api_key": "AIzaTesteChaveFalsa123"})
    assert response.status_code == 200, response.text

    with db() as conn:
        stored = conn.execute("SELECT value FROM settings WHERE key = 'GEMINI_API_KEY'").fetchone()[0]
    assert "AIzaTesteChaveFalsa123" not in stored
    assert admin.get("/api/admin/settings").json()["gemini_configured"] is True

    # Volta ao estado sem chave para os outros testes.
    from jdrel.settings_store import setting_set

    setting_set("GEMINI_API_KEY", "")
