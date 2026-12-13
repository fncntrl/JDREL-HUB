"""Configuração dos testes.

Cada execução usa um banco e uma pasta de gravações temporários: os testes
nunca mexem no banco real (data/) nem acessam a internet — o Gemini e a
Central de Soluções são simulados.
"""

from __future__ import annotations

import os
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_TMP = Path(tempfile.mkdtemp(prefix="jdrel-tests-"))

# Precisa vir antes de importar o pacote: config.py lê estas variáveis ao carregar.
os.environ["APP_DATA_DIR"] = str(_TMP / "data")
os.environ["APP_STORAGE_DIR"] = str(_TMP / "storage")
os.environ["APP_ENV"] = "test"
os.environ["ADMIN_USERNAME"] = "admin_teste"
os.environ["ADMIN_PASSWORD"] = "SenhaAdminTeste123"
# Variáveis do .env local que mudariam o comportamento dos testes.
for name in ("GEMINI_API_KEY", "GROQ_API_KEY", "GEMINI_MODEL", "SETTINGS_ENCRYPTION_KEY"):
    os.environ[name] = ""

sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from jdrel.main import app  # noqa: E402
from jdrel.routes import auth as auth_routes  # noqa: E402

ADMIN = {"username": "admin_teste", "password": "SenhaAdminTeste123"}
PASSWORD = "SenhaTecnico12345"


@pytest.fixture(scope="session")
def admin():
    """Cliente logado como administrador (sobe a aplicação uma vez)."""
    with TestClient(app) as client:
        response = client.post("/api/login", json=ADMIN)
        assert response.status_code == 200, response.text
        yield client


@pytest.fixture(autouse=True)
def _no_internet(monkeypatch):
    """Nenhum teste acessa a internet: qualquer requisição externa falha na hora."""
    import httpx

    async def blocked(self, request, *args, **kwargs):
        raise httpx.ConnectError(f"sem internet nos testes: {request.url.host}", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", blocked)


@pytest.fixture(autouse=True)
def _reset_login_limit():
    """Os limites (tentativas de login, chamadas à IA) são globais: zera entre os testes."""
    from jdrel import deps

    auth_routes._login_failures.clear()
    auth_routes._register_attempts.clear()
    deps._ai_calls.clear()
    yield
    auth_routes._login_failures.clear()
    auth_routes._register_attempts.clear()
    deps._ai_calls.clear()


def new_client(username: str, password: str = PASSWORD) -> TestClient:
    """Outro navegador (cookies próprios) logado com o usuário informado."""
    client = TestClient(app)
    response = client.post("/api/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return client


@pytest.fixture
def make_user(admin):
    """Cria um usuário (técnico por padrão) e devolve (dados, cliente logado)."""

    def _make(profile_id: str = "tecnico", **extra):
        email = f"user_{uuid.uuid4().hex[:8]}@jdrel.com.br"
        response = admin.post(
            "/api/admin/users/create",
            json={"email": email, "password": PASSWORD, "profile_id": profile_id, **extra},
        )
        assert response.status_code == 200, response.text
        # Técnicos entram pelo e-mail corporativo.
        return response.json(), new_client(email)

    return _make


@pytest.fixture
def tech(make_user):
    """Um técnico novo, já logado."""
    return make_user()


@pytest.fixture
def attendance(admin):
    """Cria um atendimento do administrador com duas falas transcritas."""

    def _make(client=None, texts=None):
        client = client or admin
        response = client.post("/api/attendances", json={})
        assert response.status_code == 200, response.text
        attendance_id = response.json()["id"]
        texts = texts or [
            ("cliente", "O Agente de Comunicação está parado e não envia os arquivos."),
            ("tecnico", "Vou reiniciar o Agente de Comunicação no servidor."),
        ]
        segments = [
            {"source": source, "start": index * 8.0, "end": index * 8.0 + 7, "text": text}
            for index, (source, text) in enumerate(texts)
        ]
        response = client.post(f"/api/attendances/{attendance_id}/live-segments", json={"segments": segments})
        assert response.status_code == 200, response.text
        return attendance_id

    return _make


@pytest.fixture
def fake_gemini(monkeypatch):
    """Substitui as chamadas ao Gemini por uma resposta fixa (sem internet).

    Use `fake_gemini.reply = {...}` para mudar a resposta; `fake_gemini.calls`
    guarda os prompts recebidos.
    """
    import json

    from jdrel.routes import analysis
    from jdrel.services import central, gemini

    class Fake:
        reply: dict = {}
        calls: list = []

        async def __call__(self, prompt, *args, **kwargs):
            self.calls.append({"prompt": prompt, "label": kwargs.get("label")})
            return json.dumps(self.reply, ensure_ascii=False)

    fake = Fake()
    fake.calls = []
    for module in (gemini, analysis, central):
        if hasattr(module, "gemini_call"):
            monkeypatch.setattr(module, "gemini_call", fake)
    # Sem chave real: a transcrição de reserva não tenta acessar a internet.
    return fake
