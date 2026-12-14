"""Chamadas ao Gemini, com troca automática de modelo quando um falha."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import httpx
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

from jdrel.config import DEFAULT_GEMINI_FALLBACKS, DEFAULT_GEMINI_MODEL, GEMINI_CALL_TIMEOUT, log
from jdrel.http_client import get_http_client
from jdrel.settings_store import effective_setting

def gemini_model() -> str:
    return effective_setting(
        "GEMINI_MODEL",
        "GEMINI_MODEL",
        DEFAULT_GEMINI_MODEL,
    )


def _gemini_parts(
    prompt: str,
    image_paths: list[Path],
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = [
        {"text": prompt}
    ]

    for path in image_paths[:12]:
        try:
            data = path.read_bytes()
        except OSError:
            continue

        if len(data) > 2 * 1024 * 1024:
            continue

        mime = (
            "image/png"
            if path.suffix.lower() == ".png"
            else "image/jpeg"
        )

        time_match = re.search(
            r"_(\d+)s$",
            path.stem,
        )

        frame_second = (
            time_match.group(1)
            if time_match
            else "desconhecido"
        )

        parts.append(
            {
                "text": (
                    "Quadro da tela capturado aproximadamente "
                    f"no segundo {frame_second} do atendimento:"
                )
            }
        )

        parts.append(
            {
                "inlineData": {
                    "mimeType": mime,
                    "data": base64.b64encode(data).decode(),
                }
            }
        )

    return parts


async def gemini_call(
    prompt: str,
    image_paths: list[Path] | None = None,
    extra_parts: list[dict[str, Any]] | None = None,
    thinking: str | None = None,
    label: str = "gemini",
    timeout: float = GEMINI_CALL_TIMEOUT,
    max_models: int | None = None,
    primary_timeout: float | None = None,
    fallback_thinking: str | None = None,
) -> str:
    """Chama o Gemini. Se o modelo configurado estiver sobrecarregado (503),
    sem cota (429), indisponível ou demorar mais que `timeout`, tenta os
    modelos reserva em sequência. thinking ("low", "medium") limita o
    raciocínio interno do modelo. primary_timeout limita a espera pelo
    modelo configurado (o reserva vem logo); fallback_thinking é o nível de
    raciocínio dos modelos reserva (ex.: "minimal", bem mais rápido)."""
    api_key = await run_in_threadpool(
        effective_setting,
        "GEMINI_API_KEY",
        "GEMINI_API_KEY",
    )

    if not api_key:
        raise HTTPException(
            status_code=503,
            detail=(
                "Configure a chave do Google Gemini "
                "nas configurações administrativas."
            ),
        )

    parts = await run_in_threadpool(
        _gemini_parts,
        prompt,
        image_paths or [],
    )

    if extra_parts:
        parts.extend(extra_parts)

    chain = gemini_model_chain()
    configured = chain[0] if chain else ""
    # Modelos que falharam há pouco ficam fora da fila por 5 min: sem isso, toda
    # chamada esperava de novo o modelo travado (até 75 s) antes do reserva.
    now = time.monotonic()
    resting = {m for m in chain if _model_cooldown.get(m, 0) > now}

    if resting and len(resting) < len(chain):
        chain = [m for m in chain if m not in resting]

    chain = chain[:max_models] if max_models else chain
    failures: list[str] = []
    started = time.monotonic()

    for index, model in enumerate(chain):
        last = index == len(chain) - 1
        attempt_started = time.monotonic()

        # O último modelo da fila recebe mais tempo antes de desistir.
        model_timeout = timeout * 2 if last else timeout
        model_thinking = thinking
        if model == configured and primary_timeout and not last:
            model_timeout = min(model_timeout, primary_timeout)
        if model != configured and fallback_thinking and thinking:
            model_thinking = fallback_thinking

        try:
            result = await _gemini_request(
                api_key,
                model,
                parts,
                model_thinking,
                model_timeout,
            )
        except _GeminiRetryable as exc:
            failures.append(f"{model}: {exc}")
            _model_cooldown[model] = time.monotonic() + GEMINI_MODEL_COOLDOWN
            log.warning(
                "Gemini %s: %s falhou em %.1f s (%s); %s",
                label,
                model,
                time.monotonic() - attempt_started,
                exc,
                "sem mais modelos" if last else "tentando o próximo modelo",
            )
            continue

        _model_cooldown.pop(model, None)
        _gemini_used_model.set(model)
        log.info(
            "Gemini %s: %s respondeu em %.1f s (thinking=%s)",
            label,
            model,
            time.monotonic() - started,
            model_thinking or "padrão",
        )
        return result

    raise HTTPException(
        status_code=503,
        detail=(
            "O Gemini está sobrecarregado no momento e nenhum dos modelos "
            "respondeu. Tente novamente em alguns instantes. "
            f"({'; '.join(failures)[:600]})"
        ),
    )


class _GeminiRetryable(Exception):
    """Falha passageira ou do modelo: vale tentar outro modelo."""


# Modelo que efetivamente respondeu à última chamada desta requisição.
_gemini_used_model: contextvars.ContextVar[str] = contextvars.ContextVar(
    "gemini_used_model",
    default="",
)


# Modelo que falhou (cota, sobrecarga, demora, inexistente) → até quando
# fica em pausa (time.monotonic()).
GEMINI_MODEL_COOLDOWN = 300

_model_cooldown: dict[str, float] = {}


# (modelo, nível) que recusaram o thinkingConfig: não envia de novo.
_thinking_unsupported: set[tuple[str, str]] = set()


def gemini_model_chain() -> list[str]:
    """Modelo configurado primeiro; depois os reserva, sem repetir."""
    configured = gemini_model()
    reserves = [
        name.strip()
        for name in os.getenv(
            "GEMINI_FALLBACK_MODELS",
            ",".join(DEFAULT_GEMINI_FALLBACKS),
        ).split(",")
        if name.strip()
    ]

    return list(dict.fromkeys([configured, *reserves]))


async def _gemini_request(
    api_key: str,
    model: str,
    parts: list[dict[str, Any]],
    thinking: str | None,
    timeout: float,
) -> str:
    url = (
        "https://generativelanguage.googleapis.com/"
        f"v1beta/models/{model}:generateContent"
    )
    generation_config: dict[str, Any] = {
        "temperature": 0.2,
        "responseMimeType": "application/json",
    }

    if thinking and (model, thinking) not in _thinking_unsupported:
        generation_config["thinkingConfig"] = {"thinkingLevel": thinking}

    # Uma nova tentativa rápida no mesmo modelo para picos de 1-2 s;
    # depois disso, o próximo modelo da fila.
    for delay in (1.5, None):
        try:
            # A chave vai no cabeçalho, não na URL (URLs acabam em logs).
            response = await get_http_client().post(
                url,
                headers={"x-goog-api-key": api_key},
                json={
                    "contents": [{"role": "user", "parts": parts}],
                    "generationConfig": generation_config,
                },
                timeout=timeout,
            )
        except httpx.TimeoutException:
            raise _GeminiRetryable(f"sem resposta em {timeout:.0f} s")
        except httpx.HTTPError as exc:
            raise _GeminiRetryable(f"falha de conexão: {str(exc)[:120]}")

        # Modelo que não aceita o nível de raciocínio: repete sem ele.
        if (
            response.status_code == 400
            and "thinkingConfig" in generation_config
            and "thinking" in response.text.lower()
        ):
            _thinking_unsupported.add((model, thinking))
            generation_config.pop("thinkingConfig")
            continue

        if response.status_code in (429, 500, 502, 503, 504) and delay:
            await asyncio.sleep(delay)
            continue

        break

    status = response.status_code

    if status in (429, 500, 502, 503, 504, 404):
        # Sobrecarga, cota esgotada ou modelo inexistente para esta chave.
        raise _GeminiRetryable(f"HTTP {status}")

    if status >= 400:
        # Chave inválida, pedido malformado etc.: outro modelo não resolve.
        # Detalhe do provedor só no log do servidor, não para o navegador.
        log.warning("Gemini recusou o pedido (%s): %s", status, response.text[:700])
        raise HTTPException(
            status_code=502,
            detail=(
                f"Erro da API Gemini ({status}). Se persistir, o administrador "
                "deve conferir a chave em Chaves API & Conta."
            ),
        )

    try:
        body = response.json()
    except ValueError:
        # Página de erro de proxy/rede no lugar do JSON da API.
        raise _GeminiRetryable(f"resposta inválida (HTTP {status})")

    if not isinstance(body, dict):
        raise _GeminiRetryable("resposta inválida")

    candidates = body.get("candidates") or []

    if not candidates:
        feedback = body.get("promptFeedback", {})
        raise HTTPException(
            status_code=502,
            detail=(
                "O Gemini não retornou uma resposta válida. "
                f"Detalhes: {str(feedback)[:500]}"
            ),
        )

    content = candidates[0].get("content") or {}
    result = "".join(
        part.get("text", "")
        for part in content.get("parts") or []
        if isinstance(part, dict)
    )

    if not result.strip():
        raise _GeminiRetryable("resposta vazia")

    return result


def extract_json(
    text_value: str,
) -> dict[str, Any]:
    cleaned = text_value.strip()

    cleaned = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        cleaned,
        flags=re.I,
    )

    try:
        data = json.loads(cleaned)

        return (
            data
            if isinstance(data, dict)
            else {"resultado": data}
        )

    except json.JSONDecodeError:
        match = re.search(
            r"\{[\s\S]*\}",
            cleaned,
        )

        if match:
            try:
                data = json.loads(match.group(0))

                return (
                    data
                    if isinstance(data, dict)
                    else {"resultado": data}
                )

            except json.JSONDecodeError:
                pass

    return {
        "resposta_textual": text_value
    }
