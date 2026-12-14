"""Análise automática + registro SGD, com o Gemini simulado."""

from jdrel.services.central import upsert_central_doc

REGISTRO = (
    "Conforme conversamos, o Agente de Comunicação estava parado. "
    "Reiniciei o agente no servidor e, depois disso, você reenviou um "
    "arquivo e o envio saiu normalmente."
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
    # O registro é a resposta do técnico ao cliente, falando com ele.
    assert "RESPOSTA DO TÉCNICO AO CLIENTE" in rules
    assert '("você")' in rules
    # O modelo antigo (lista fixa e 3ª pessoa) agora é proibido.
    assert 'NÃO use: "Procedimentos realizados"' in rules
    assert "Nunca fale\n  do cliente em 3ª pessoa" in rules
    # Fidelidade aos fatos continua obrigatória.
    assert "Não invente ações" in rules
    assert "Não diga que resolveu sem evidência" in rules


def test_tamanho_do_registro_entra_nas_regras():
    from jdrel.services.sgd import LENGTH_INSTRUCTIONS, sgd_instructions

    for mode, text in LENGTH_INSTRUCTIONS.items():
        assert text in sgd_instructions(text), mode


def test_modulo_e_assunto_pelo_problema_principal():
    """Caso real: Agente de Comunicação parado (resolvido) e depois uma
    dúvida de Folha. Foi para a fila de Folha; tinha que ir para SUtecnica."""
    from jdrel.services.sgd import sgd_instructions

    for modules in (None, ["Utilitários", "Folha"]):
        rules = sgd_instructions("normal", modules)
        assert "PROBLEMA PRINCIPAL" in rules
        assert "NÃO mudam o módulo" in rules
        assert "Agente de Comunicação" in rules and "Utilitários" in rules
        assert "OnBalance) → OnBalance" in rules
        assert "problema principal (o mesmo do 'modulo')" in rules
