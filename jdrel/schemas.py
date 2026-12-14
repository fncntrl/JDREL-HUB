"""Modelos de entrada (corpo JSON) das rotas da API."""

from __future__ import annotations

from pydantic import BaseModel, Field


class LoginInput(BaseModel):
    # E-mail corporativo (ou usuário, só para administradores).
    username: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class RegisterInput(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=10, max_length=256)


class ForgotPasswordInput(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class ResetPasswordInput(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=10, max_length=256)


class ConfirmEmailInput(BaseModel):
    token: str = Field(min_length=20, max_length=200)


class MailTestInput(BaseModel):
    to: str = Field(default="", max_length=254)


class PresenceInput(BaseModel):
    tab_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    online: bool = True


class FrameInput(BaseModel):
    # Segundo do atendimento (até 24 h); inf/NaN/negativo derrubavam a rota.
    second: float = Field(ge=0, le=86400, allow_inf_nan=False)
    # Imagem em base64 (o servidor ainda descarta quadros acima de 2 MB).
    data_url: str = Field(max_length=3_000_000)


class FramesInput(BaseModel):
    frames: list[FrameInput] = Field(
        default_factory=list,
        max_length=16,
    )


class AnalyzeInput(BaseModel):
    notes: str = Field(
        default="",
        max_length=8000,
    )

    # Gera também o registro SGD na mesma chamada ao Gemini.
    with_sgd: bool = False


class GenerateInput(BaseModel):
    mode: str = Field(
        default="normal",
        pattern="^(normal|short|didactic)$",
    )

    notes: str = Field(
        default="",
        max_length=8000,
    )


class ValidateInput(BaseModel):
    sgd_text: str = Field(
        min_length=1,
        max_length=15000,
    )


class LiveSegment(BaseModel):
    source: str = Field(pattern="^(cliente|tecnico)$")
    start: float = Field(ge=0, le=24 * 3600)
    end: float | None = Field(default=None, ge=0, le=24 * 3600)
    text: str = Field(min_length=1, max_length=5000)


class LiveSegmentsInput(BaseModel):
    segments: list[LiveSegment] = Field(default_factory=list, max_length=50)


class BulkDeleteInput(BaseModel):
    # Lista de ids, ou all=True para apagar todos os que o usuário pode ver.
    ids: list[str] = Field(default_factory=list, max_length=1000)
    all: bool = False
    # Atendimentos que não devem ser apagados (ex.: o que está sendo gravado).
    exclude_ids: list[str] = Field(default_factory=list, max_length=20)


class KeyTestInput(BaseModel):
    provider: str = Field(pattern="^(groq|gemini)$")
    api_key: str = Field(default="", max_length=500)
    model: str = Field(default="", max_length=100)


class SettingsInput(BaseModel):
    groq_api_key: str = Field(
        default="",
        max_length=500,
    )

    gemini_api_key: str = Field(
        default="",
        max_length=500,
    )

    # None = não alterar o modelo salvo.
    groq_model: str | None = Field(
        default=None,
        max_length=100,
    )

    gemini_model: str | None = Field(
        default=None,
        max_length=100,
    )

    # Login com o Google (OAuth). None = manter; o secret vazio também mantém.
    google_client_id: str | None = Field(default=None, max_length=200)
    google_client_secret: str | None = Field(default=None, max_length=200)

    # E-mail de envio (recuperação de senha). None = manter; senha vazia mantém.
    smtp_host: str | None = Field(default=None, max_length=200)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_user: str | None = Field(default=None, max_length=254)
    smtp_password: str | None = Field(default=None, max_length=200)
    smtp_from: str | None = Field(default=None, max_length=254)

    central_url: str = Field(
        default="",
        max_length=500,
    )

    # None mantém o valor atual (compatível com clientes antigos).
    central_auto_search: bool | None = None
    central_local_first: bool | None = None


class CentralLinksInput(BaseModel):
    urls: str = Field(min_length=10, max_length=20000)


class KnowledgeArticleInput(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=20, max_length=100000)
    url: str = Field(default="", max_length=1000)


class UserInput(BaseModel):
    # Opcional: sem usuário, o login é o próprio e-mail.
    username: str = Field(
        default="",
        max_length=80,
    )

    email: str = Field(default="", max_length=254)

    full_name: str = Field(default="", max_length=120)

    password: str = Field(
        min_length=10,
        max_length=256,
    )

    role: str = Field(
        default="tecnico",
        pattern="^(tecnico|admin)$",
    )

    profile_id: str | None = Field(default=None, max_length=64)

    queue_ids: list[str] = Field(default_factory=list, max_length=50)


class UserUpdateInput(BaseModel):
    full_name: str | None = Field(default=None, max_length=120)
    email: str | None = Field(default=None, max_length=254)
    role: str | None = Field(default=None, pattern="^(tecnico|admin)$")
    profile_id: str | None = Field(default=None, max_length=64)
    active: bool | None = None
    queue_ids: list[str] | None = Field(default=None, max_length=50)
    password: str | None = Field(default=None, min_length=10, max_length=256)


class ProfileInput(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    access: str = Field(default="tecnico", pattern="^(tecnico|admin)$")


class OnboardingInput(BaseModel):
    queue_ids: list[str] = Field(default_factory=list, max_length=50)


class QueueModulesInput(BaseModel):
    modules: list[str] = Field(default_factory=list, max_length=60)


class QueueInput(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class SgdSaveInput(BaseModel):
    sgd_text: str = Field(
        max_length=15000,
    )


class SgdSummaryInput(BaseModel):
    module: str = Field(default="", max_length=60)
    subject: str = Field(default="", max_length=200)
    question: str = Field(default="", max_length=2000)
