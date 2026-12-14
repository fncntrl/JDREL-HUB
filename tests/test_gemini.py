"""Gemini: troca de modelo, pausa do modelo que falhou e leitura do JSON."""

import asyncio

import httpx
import pytest
from fastapi import HTTPException

from jdrel.services import gemini


@pytest.fixture
def chain(monkeypatch):
    """Fila 'lento' → 'reserva', com chave configurada e requisição simulada."""
    monkeypatch.setattr(gemini, "gemini_model", lambda: "lento")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "reserva")
    monkeypatch.setattr(gemini, "effective_setting", lambda *args, **kwargs: "chave-de-teste")
    gemini._model_cooldown.clear()
    calls: list[str] = []
    failing = {"lento"}

    async def fake_request(api_key, model, parts, thinking, timeout):
        calls.append(model)
        if model in failing:
            raise gemini._GeminiRetryable("sem resposta em 75 s")
        return '{"ok": true}'

    monkeypatch.setattr(gemini, "_gemini_request", fake_request)
    yield calls, failing
    gemini._model_cooldown.clear()


def test_modelo_reserva_assume_quando_o_primeiro_falha(chain):
    calls, _ = chain
    assert asyncio.run(gemini.gemini_call("oi")) == '{"ok": true}'
    assert calls == ["lento", "reserva"]


def test_modelo_que_falhou_fica_em_pausa(chain):
    """Sem a pausa, toda chamada esperava o modelo travado (até 75 s) de novo."""
    calls, _ = chain
    asyncio.run(gemini.gemini_call("primeira"))
    calls.clear()

    asyncio.run(gemini.gemini_call("segunda"))
    assert calls == ["reserva"]


def test_todos_em_pausa_ainda_tenta(chain):
    calls, failing = chain
    failing.add("reserva")
    with pytest.raises(HTTPException) as error:
        asyncio.run(gemini.gemini_call("1"))
    assert error.value.status_code == 503

    # Os dois estão em pausa: tenta a fila normal mesmo assim.
    failing.clear()
    calls.clear()
    assert asyncio.run(gemini.gemini_call("2")) == '{"ok": true}'
    assert calls == ["lento"]


def test_resposta_que_nao_e_json_vira_erro_tratado(monkeypatch):
    class FakeClient:
        async def post(self, *args, **kwargs):
            return httpx.Response(200, text="<html>Erro do proxy</html>")

    monkeypatch.setattr(gemini, "get_http_client", lambda: FakeClient())
    with pytest.raises(gemini._GeminiRetryable):
        asyncio.run(gemini._gemini_request("k", "modelo", [{"text": "oi"}], None, 5))


def test_sem_chave_avisa_para_configurar(monkeypatch):
    monkeypatch.setattr(gemini, "effective_setting", lambda *args, **kwargs: "")
    with pytest.raises(HTTPException) as error:
        asyncio.run(gemini.gemini_call("oi"))
    assert error.value.status_code == 503


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1}', {"a": 1}),
        ('```json\n{"a": 2}\n```', {"a": 2}),
        ('Claro! Aqui está: {"a": 3} espero ter ajudado', {"a": 3}),
        ("[1, 2]", {"resultado": [1, 2]}),
        ("sem json nenhum", {"resposta_textual": "sem json nenhum"}),
    ],
)
def test_extract_json(raw, expected):
    assert gemini.extract_json(raw) == expected


def test_registro_espera_menos_o_principal_e_o_reserva_pensa_menos(monkeypatch):
    """Google sobrecarregado: o principal tem 40 s (não 75) e o reserva
    responde com raciocínio mínimo. Antes passava de 2 minutos."""
    monkeypatch.setattr(gemini, "gemini_model", lambda: "principal")
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "reserva,outro")
    monkeypatch.setattr(gemini, "effective_setting", lambda *args, **kwargs: "chave-de-teste")
    gemini._model_cooldown.clear()
    calls = []

    async def fake_request(api_key, model, parts, thinking, timeout):
        calls.append((model, thinking, timeout))
        if model == "principal":
            raise gemini._GeminiRetryable("sem resposta")
        return '{"ok": true}'

    monkeypatch.setattr(gemini, "_gemini_request", fake_request)
    try:
        asyncio.run(gemini.gemini_call("oi", thinking="low", timeout=75, primary_timeout=40, fallback_thinking="minimal"))
        assert calls == [("principal", "low", 40), ("reserva", "minimal", 75)]

        # Sem as opções (ex.: transcrição): continua como antes.
        gemini._model_cooldown.clear()
        calls.clear()
        asyncio.run(gemini.gemini_call("oi", thinking="low", timeout=75))
        assert calls == [("principal", "low", 75), ("reserva", "low", 75)]
    finally:
        gemini._model_cooldown.clear()


def test_nivel_recusado_vale_so_para_aquele_nivel(monkeypatch):
    sent = []

    class FakeClient:
        async def post(self, url, json=None, **kwargs):
            level = json["generationConfig"].get("thinkingConfig", {}).get("thinkingLevel")
            sent.append(level)
            if level == "minimal":
                return httpx.Response(400, text="thinking level not supported")
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]})

    monkeypatch.setattr(gemini, "get_http_client", lambda: FakeClient())
    gemini._thinking_unsupported.clear()
    try:
        asyncio.run(gemini._gemini_request("k", "m", [{"text": "oi"}], "minimal", 5))
        asyncio.run(gemini._gemini_request("k", "m", [{"text": "oi"}], "low", 5))
        # "minimal" recusado: repete sem; "low" continua sendo enviado.
        assert sent == ["minimal", None, "low"]
    finally:
        gemini._thinking_unsupported.clear()
