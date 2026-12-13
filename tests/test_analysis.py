"""Análise automática + registro SGD, com o Gemini simulado."""

from jdrel.services.central import upsert_central_doc

REGISTRO = (
    "Cliente relatou que o Agente de Comunicação estava parado.\n"
    "Procedimentos realizados:\n"
    "1. Reiniciei o Agente de Comunicação no servidor.\n"
    "2. Confirmei com o cliente que o envio voltou a funcionar."
)


def _artigo_agente():
    return upsert_central_doc(
        {
            "code": 8189,
            "title": "Como reiniciar Agente de Comunicação?",
            "body": "Para reiniciar o Agente de Comunicação acesse Utilitários > Agente de Comunicação e clique em Reiniciar. " * 3,
            "url": "https://suporte.dominioatendimento.com/central/faces/solucao.html?codigo=8189",
            "module": "Utilitários",
            "module_id": 14,
        }
    )


def test_analise_com_sgd_na_mesma_chamada(admin, attendance, fake_gemini):
    doc_id = _artigo_agente()
    fake_gemini.reply = {
        "problema": "Agente de Comunicação parado",
        "artigos_relevantes": [
            {"id": doc_id, "justificativa": "Mesmo problema", "relevancia": 0.9},
            {"id": ["lista", "invalida"], "relevancia": 1},  # resposta malformada do Gemini
            {"id": "id-que-nao-existe", "relevancia": 1},
        ],
        "sgd": {"modulo": "Utilitários", "assunto": "Utilitários - Agente parado", "duvida": "Preciso de ajuda.", "registro": REGISTRO},
    }
    attendance_id = attendance()

    response = admin.post(f"/api/attendances/{attendance_id}/analyze", json={"notes": "", "with_sgd": True})
    assert response.status_code == 200, response.text
    data = response.json()

    assert [a["id"] for a in data["articles"]] == [doc_id]
    assert data["sgd"]["registro"] == REGISTRO
    assert len(fake_gemini.calls) == 1  # base local encontrou o artigo: sem chamada extra para termos
    assert "Como reiniciar Agente de Comunicação?" in fake_gemini.calls[0]["prompt"]

    saved = admin.get(f"/api/attendances/{attendance_id}").json()
    assert saved["sgd_text"] == REGISTRO
    assert saved["sgd_module"] == "Utilitários"


def test_analise_sem_transcricao_nem_notas(admin, fake_gemini):
    attendance_id = admin.post("/api/attendances", json={}).json()["id"]
    response = admin.post(f"/api/attendances/{attendance_id}/analyze", json={"notes": ""})
    assert response.status_code == 400


def test_gerar_sgd_sem_analise(admin, attendance, fake_gemini):
    fake_gemini.reply = {"modulo": "Utilitários", "assunto": "Utilitários - Agente", "duvida": "Ajuda.", "registro": REGISTRO}
    attendance_id = attendance()

    response = admin.post(f"/api/attendances/{attendance_id}/generate", json={"mode": "short"})
    assert response.status_code == 200, response.text
    assert response.json()["registro"] == REGISTRO
    versions = admin.get(f"/api/attendances/{attendance_id}/versions").json()["items"]
    assert versions


def test_registro_vazio_do_gemini_vira_erro_claro(admin, attendance, fake_gemini):
    fake_gemini.reply = {"modulo": "Geral"}
    attendance_id = attendance()
    response = admin.post(f"/api/attendances/{attendance_id}/generate", json={"mode": "normal"})
    assert response.status_code == 502
    assert "registro" in response.json()["detail"]


def test_regras_do_registro_em_primeira_pessoa():
    from jdrel.services.sgd import sgd_instructions

    rules = sgd_instructions("normal")
    assert "PRIMEIRA PESSOA" in rules
    assert "Procedimentos realizados:" in rules
    assert "Resultado não confirmado durante o atendimento" in rules
