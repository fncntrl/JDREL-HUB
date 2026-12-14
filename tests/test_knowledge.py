"""Base de procedimentos: termos de busca, busca local e importação de módulos."""

import time

import pytest

from jdrel.database import db
from jdrel.services import central, central_import
from jdrel.services.central import local_central_search, local_central_terms, local_search_is_weak, upsert_central_doc

MODULO_TESTE = 13  # Escrita Fiscal


def _doc(code, title, body, module_id=MODULO_TESTE):
    return upsert_central_doc(
        {
            "code": code,
            "title": title,
            "body": body,
            "url": central.central_url(code),
            "module": central.CENTRAL_MODULES.get(module_id, "Teste"),
            "module_id": module_id,
        }
    )


@pytest.fixture(scope="module")
def base_exemplo(admin):
    ids = {
        "c170": _doc(
            990001,
            "SPED Fiscal: erro no registro C170 produto não existe no 0200",
            "Ao validar o SPED Fiscal o registro C170 informa produto não cadastrado no registro 0200. "
            "Acesse Arquivos > Produtos e confira o código.",
        ),
        "rescisao": _doc(
            990002,
            "Como calcular rescisão complementar?",
            "Para calcular a rescisão complementar acesse Processos > Rescisão > Complementar e informe a competência.",
            module_id=1,
        ),
        "outro": _doc(
            990003,
            "Como cadastrar feriados municipais?",
            "Acesse Controle > Feriados e cadastre o feriado do município, depois salve o cadastro.",
            module_id=1,
        ),
    }
    yield ids
    with db() as conn:
        conn.executemany("DELETE FROM knowledge_docs WHERE id = ?", [(doc_id,) for doc_id in ids.values()])


@pytest.mark.parametrize(
    ("fala", "esperado"),
    [
        ("Na hora de validar o SPED deu erro no registro C170, diz que o produto não existe no 0200", "C170"),
        ("Preciso calcular a rescisão complementar do funcionário", "rescisão complementar"),
        ("Não consigo acessar o Onvio Processos, aparece senha inválida", "onvio processos"),
    ],
)
def test_termos_locais(fala, esperado):
    terms = local_central_terms(fala)
    assert any(esperado.lower() in term.lower() for term in terms), terms


def test_busca_local_encontra_o_artigo_certo(base_exemplo):
    fala = "Deu erro no SPED, registro C170, diz que o produto não existe no 0200"
    found = local_central_search(local_central_terms(fala), fala)
    assert found and found[0]["doc_id"] == base_exemplo["c170"]
    assert not local_search_is_weak(found)


def test_busca_local_fraca_quando_nada_confirma(base_exemplo):
    found = local_central_search(["impressora térmica"], "a impressora térmica não imprime")
    assert local_search_is_weak(found)


def test_listagem_por_modulo_e_busca(base_exemplo, tech, admin):
    _, tech_client = tech
    # Os artigos dos módulos aparecem só no painel do administrador.
    assert tech_client.get("/api/knowledge/modules").status_code == 403
    assert tech_client.get(f"/api/knowledge?module_id={MODULO_TESTE}").status_code == 403

    client = admin
    modules = client.get("/api/knowledge/modules").json()
    assert any(item["module_id"] == MODULO_TESTE and item["count"] >= 1 for item in modules["items"])

    by_module = client.get(f"/api/knowledge?module_id={MODULO_TESTE}").json()
    assert base_exemplo["c170"] in [item["id"] for item in by_module["items"]]

    searched = client.get("/api/knowledge", params={"q": "rescisão complementar"}).json()
    assert [item["id"] for item in searched["items"]][:1] == [base_exemplo["rescisao"]]

    assert client.get("/api/knowledge", params={"q": '"" *'}).status_code == 200
    # Importar módulos é só do administrador.
    assert tech_client.post(f"/api/admin/central/modules/{MODULO_TESTE}/import").status_code == 403


def _artigo_central(code, module_id):
    return {
        "code": code,
        "title": f"Artigo importado {code}",
        "body": f"Procedimento do artigo {code}: acesse o menu e confira o cadastro antes de salvar.",
        "url": central.central_url(code),
        "module": "",
        "module_id": None,
    }


def _wait_import(admin, timeout=10):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        if admin.get("/api/admin/central/modules").json()["running"] is None:
            return
        time.sleep(0.05)
    raise AssertionError("a importação não terminou")


def test_importar_modulo_paginado_sem_duplicar(admin, monkeypatch):
    module_id = 14  # Utilitários
    pages = {1: [_artigo_central(880000 + i, module_id) for i in range(100)],
             2: [_artigo_central(880100 + i, module_id) for i in range(30)]}
    asked: list[int] = []

    async def fake_request(params, timeout=15):
        page = int(params["numeroPagina"])
        asked.append(page)
        assert params["modulosSolucoes"] == str(module_id)
        return [dict(a) for a in pages.get(page, [])], 130

    monkeypatch.setattr(central_import, "central_request", fake_request)
    monkeypatch.setattr(central_import, "CENTRAL_IMPORT_PAUSE", 0)

    for _ in range(2):  # a segunda importação atualiza, não duplica
        assert admin.post(f"/api/admin/central/modules/{module_id}/import").status_code == 200
        _wait_import(admin)

    assert asked == [1, 2, 1, 2]
    status = next(i for i in admin.get("/api/admin/central/modules").json()["items"] if i["module_id"] == module_id)
    assert status["status"] == "done" and status["imported"] == 130 and status["total"] == 130
    with db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM knowledge_docs WHERE code BETWEEN 880000 AND 880199").fetchone()[0]
        modules = {row[0] for row in conn.execute("SELECT DISTINCT module_id FROM knowledge_docs WHERE code BETWEEN 880000 AND 880199")}
    assert count == 130 and modules == {module_id}

    assert admin.delete(f"/api/admin/central/modules/{module_id}/docs").json()["deleted"] >= 130


def test_importacao_simultanea_recusada(admin, monkeypatch):
    async def slow_request(params, timeout=15):
        import asyncio

        await asyncio.sleep(0.5)
        return [], 0

    monkeypatch.setattr(central_import, "central_request", slow_request)
    assert admin.post("/api/admin/central/modules/28/import").status_code == 200
    assert admin.post("/api/admin/central/modules/29/import").status_code == 409
    assert admin.delete("/api/admin/central/modules/28/docs").status_code == 409
    _wait_import(admin)
    assert admin.post("/api/admin/central/modules/99999/import").status_code == 404
