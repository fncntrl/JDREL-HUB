"""Rotas da IA: análise, geração e validação do SGD e artigos da Central."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from jdrel.config import AI_THINKING_LEVEL, GEMINI_PRIMARY_TIMEOUT, log
from jdrel.database import db, load_segments, write_audit
from jdrel.deps import editable_attendance_row, get_current_user, limit_ai_calls
from jdrel.schemas import AnalyzeInput, CentralLinksInput, GenerateInput, ValidateInput
from jdrel.services.ai_jobs import ai_job
from jdrel.services.central import CENTRAL_HOST, _attendance_links, _links_summary, _save_attendance_links, central_auto_search_enabled, central_candidates, central_codes, central_local_first_enabled, fetch_central_article, linked_central_docs, local_central_search, local_central_terms, search_and_store, upsert_central_doc
from jdrel.services.gemini import _gemini_used_model, extract_json, gemini_call, gemini_model
from jdrel.services.knowledge import knowledge_candidates, knowledge_count, knowledge_docs_by_ids
from jdrel.services.modules import module_choices
from jdrel.services.sgd import LENGTH_INSTRUCTIONS, save_generated_sgd, sgd_instructions
from jdrel.services.transcription import transcribe_pending_with_gemini, transcript_as_text
from jdrel.utils import attendance_dir, safe_json

# Registro SGD (análise, geração, validação): se o modelo principal passar de
# 40 s (o normal é 15 s), vai para o reserva, que pensa menos e responde em
# poucos segundos. Sem isso, com o Google sobrecarregado, eram 2 min ou mais.
SGD_CALL_OPTIONS = {"primary_timeout": GEMINI_PRIMARY_TIMEOUT, "fallback_thinking": "minimal"}

router = APIRouter()


@router.post("/api/attendances/{attendance_id}/analyze")
async def analyze_attendance(
    attendance_id: str,
    payload: AnalyzeInput,
    user: dict[str, str] = Depends(get_current_user),
):
    with ai_job(attendance_id):
        return await _analyze_attendance(attendance_id, payload, user)


async def _analyze_attendance(
    attendance_id: str,
    payload: AnalyzeInput,
    user: dict[str, str],
):
    limit_ai_calls(user)
    attendance = await run_in_threadpool(editable_attendance_row, attendance_id, user)

    fallback = await transcribe_pending_with_gemini(
        attendance_id,
        user["id"],
    )

    segments = await run_in_threadpool(load_segments, attendance_id)

    transcript = transcript_as_text(segments)

    if not transcript and not payload.notes.strip():
        raise HTTPException(
            status_code=400,
            detail=(
                fallback["error"]
                or (
                    "Ainda não há transcrição. Configure a chave do "
                    "Gemini ou informe notas do atendimento."
                )
            ),
        )

    search_text = (
        transcript + "\n" + payload.notes
    )[:10000]

    # Base pequena: todos os artigos vão para o Gemini, que compara pelo
    # significado (não só por palavras iguais). Base grande: pré-filtro FTS.
    total_docs = await run_in_threadpool(knowledge_count)

    candidates = await run_in_threadpool(
        knowledge_candidates,
        search_text,
        limit=60 if total_docs <= 60 else 12,
    )

    # Artigos da Central que o técnico informou: entram primeiro.
    linked = await run_in_threadpool(
        linked_central_docs,
        _attendance_links(attendance),
    )
    # Busca automática na Central de Soluções (artigos oficiais).
    central_terms: list[str] = []
    central_found: list[dict[str, Any]] = []
    central_warning = ""

    if await run_in_threadpool(central_auto_search_enabled):
        central_terms, central_found, central_warning = await central_candidates(
            transcript,
            payload.notes,
            safe_json(attendance["central_live_json"], []),
        )

    # Ordem: informados pelo técnico, Central, base local (sem repetir).
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()

    for doc in [*linked, *central_found, *candidates]:
        url = doc.get("url") or ""

        if doc["id"] in seen_ids or (url and url in seen_urls):
            continue

        seen_ids.add(doc["id"])

        if url:
            seen_urls.add(url)

        merged.append(doc)

    def body_limit(index: int) -> int:
        # Com o SGD na mesma chamada, os 2 primeiros vão com o procedimento
        # completo, para o registro usar os nomes exatos de menus.
        if index < 2 and payload.with_sgd:
            return 5000
        return 2500 if index < 4 else 800

    if total_docs <= 60:
        candidates = [
            {**doc, "body": (doc.get("body") or "")[: max(body_limit(index), 2500)]}
            for index, doc in enumerate(merged[:40])
        ]
    else:
        # Base grande: prompt enxuto. Os primeiros vão com mais texto; os
        # demais, só com o começo (o SGD carrega depois o texto completo
        # dos artigos escolhidos).
        candidates = [
            {**doc, "body": (doc.get("body") or "")[: body_limit(index)]}
            for index, doc in enumerate(merged[:16])
        ]

    def _list_frames() -> list[Path]:
        folder = attendance_dir(attendance_id) / "frames"

        return (
            sorted(folder.glob("frame_*.jpg"))
            + sorted(folder.glob("frame_*.png"))
        )

    frames = await run_in_threadpool(_list_frames)

    prompt = f"""
Você é um assistente de documentação técnica de suporte.
Analise a transcrição e os quadros de tela anexados.

Responda SOMENTE com JSON válido em português usando as chaves:

problema,
modulo,
mensagens_erro (array),
evidencias_visuais (array),
verificacoes_e_acoes_observadas (array),
orientacoes_faladas (array),
resultado (use 'não confirmado' quando não houver evidência),
pendencias (array),
procedimentos_recomendados (array),
observacoes_de_confianca (array),
artigos_relevantes (array de objetos com id, justificativa e relevancia de 0 a 1).

REGRAS:
- 'problema' e 'modulo' são do PROBLEMA PRINCIPAL: o motivo do contato,
  normalmente o primeiro problema que o cliente relatou. Assuntos que
  surgiram depois, com o principal já resolvido, entram nas outras chaves.
- Não invente telas, cliques, alterações, mensagens de erro ou resultados.
- Diferencie claramente o que foi dito do que é visível nas imagens.
- As imagens são quadros amostrados, não um vídeo contínuo.
- Se uma ação não estiver comprovada, escreva 'não confirmado'.
- Os artigos abaixo são referências reais. Os que têm
  "origem": "Central de Soluções" são artigos oficiais encontrados pela
  pesquisa automática na Central: selecione o(s) que corresponde(m) ao
  problema relatado e ao que foi feito no atendimento.
- Não afirme que um artigo é da Central oficial se a origem não estiver indicada.
- Faça correspondência semântica pelo significado do problema.
- Prefira 1 a 3 artigos realmente compatíveis a uma lista longa.
- Selecione somente IDs de artigos que realmente ajudem.
- Artigos com "informado_pelo_tecnico": true foram usados no atendimento:
  inclua-os sempre em artigos_relevantes.
- Se nenhum artigo for compatível, retorne array vazio.
- Não crie IDs nem links.

TRANSCRIÇÃO SEPARADA POR FONTE:
{transcript or '(sem transcrição automática)'}

NOTAS ADICIONAIS DO TÉCNICO:
{payload.notes or '(nenhuma)'}

ARTIGOS CANDIDATOS (CENTRAL DE SOLUÇÕES E BASE LOCAL):
{json.dumps(candidates, ensure_ascii=False)}
"""

    if payload.with_sgd:
        # Uma chamada só: análise + registro SGD.
        prompt += f"""

ALÉM DAS CHAVES ACIMA, inclua no mesmo JSON a chave "sgd": um objeto com
as chaves 'modulo', 'assunto', 'duvida' e 'registro', seguindo as regras
abaixo. Para o registro, os "ARTIGOS OFICIAIS DA CENTRAL CORRESPONDENTES"
são os artigos que você selecionou em artigos_relevantes com relevância
de 0.6 ou mais (use o texto deles na lista de candidatos acima).

--- REGRAS DO OBJETO "sgd" ---
{sgd_instructions(LENGTH_INSTRUCTIONS["normal"], module_choices())}
--- FIM DAS REGRAS DO OBJETO "sgd" ---

IMPORTANTE: responda com UM único JSON contendo as chaves da análise e a
chave "sgd". Onde as regras acima dizem "Retorne SOMENTE JSON com as chaves
'modulo', 'assunto', 'duvida' e 'registro'", isso descreve o conteúdo do
objeto "sgd".
"""

    raw = await gemini_call(
        prompt,
        frames,
        thinking=AI_THINKING_LEVEL,
        label="análise + SGD" if payload.with_sgd else "análise",
        **SGD_CALL_OPTIONS,
    )

    analysis = extract_json(raw)
    sgd_data = analysis.pop("sgd", None) if isinstance(analysis, dict) else None

    candidate_map = {
        item["id"]: item
        for item in candidates
    }

    selected_articles = []

    selected = (
        analysis.get("artigos_relevantes", [])
        if isinstance(analysis, dict)
        else []
    )

    if isinstance(selected, list):
        for choice in selected:
            if not isinstance(choice, dict):
                continue

            article_id = choice.get("id")

            # O Gemini às vezes devolve id como lista/objeto: ignora.
            if not isinstance(article_id, str) or article_id not in candidate_map:
                continue

            article = dict(
                candidate_map[article_id]
            )

            try:
                relevance = float(
                    choice.get("relevancia", 0.5)
                )
            except (TypeError, ValueError):
                relevance = 0.5

            article["relevance"] = max(
                0.0,
                min(1.0, relevance),
            )

            article["match_reason"] = str(
                choice.get(
                    "justificativa",
                    "Correspondência contextual avaliada pelo Gemini",
                )
            )[:600]

            article["description"] = article.pop(
                "body",
                "",
            )[:450]

            selected_articles.append(article)

    def _persist_analysis() -> None:
        # Não utiliza fallback lexical como se fosse confirmação da IA.
        with db() as conn:
            conn.execute(
                """
                UPDATE attendances
                SET analysis_json = ?,
                    central_json = ?,
                    notes = ?
                WHERE id = ?
                """,
                (
                    json.dumps(
                        analysis,
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        selected_articles,
                        ensure_ascii=False,
                    ),
                    payload.notes,
                    attendance_id,
                ),
            )

        write_audit(
            user["id"],
            "ai_analysis",
            attendance_id,
            (
                "Gemini; quadros="
                + str(len(frames))
                + "; artigos="
                + str(len(selected_articles))
            ),
        )

    await run_in_threadpool(_persist_analysis)

    sgd_result = None
    sgd_error = ""

    if payload.with_sgd:
        if isinstance(sgd_data, dict) and sgd_data.get("registro"):
            try:
                sgd_result = await run_in_threadpool(
                    save_generated_sgd,
                    attendance_id,
                    user,
                    sgd_data,
                    "Geração automática ao encerrar",
                    "mode=auto",
                )
            except HTTPException as exc:
                sgd_error = str(exc.detail)
        else:
            sgd_error = "A análise não trouxe o registro SGD; clique em Gerar registro SGD."

    return {
        "sgd": sgd_result,
        "sgd_error": sgd_error,
        "analysis": analysis,
        "articles": selected_articles,
        "frames_used": min(len(frames), 12),
        "model": _gemini_used_model.get() or await run_in_threadpool(gemini_model),
        "segments": segments,
        "gemini_transcribed_chunks": fallback["chunks"],
        "transcription_warning": fallback["error"],
        "central_terms": central_terms,
        "central_found": len(central_found),
        "central_warning": central_warning,
    }


@router.post("/api/attendances/{attendance_id}/generate")
async def generate_sgd(
    attendance_id: str,
    payload: GenerateInput,
    user: dict[str, str] = Depends(get_current_user),
):
    with ai_job(attendance_id):
        return await _generate_sgd(attendance_id, payload, user)


async def _generate_sgd(
    attendance_id: str,
    payload: GenerateInput,
    user: dict[str, str],
):
    limit_ai_calls(user)
    row = await run_in_threadpool(editable_attendance_row, attendance_id, user)
    segments = await run_in_threadpool(load_segments, attendance_id)

    analysis = safe_json(
        row["analysis_json"],
        {},
    )

    articles = safe_json(
        row["central_json"],
        [],
    )

    transcript = transcript_as_text(segments)

    linked = await run_in_threadpool(
        linked_central_docs,
        _attendance_links(row),
    )

    # Passo a passo completo dos artigos que a análise apontou como
    # correspondentes (até 2), para o SGD usar os nomes exatos de menus.
    def _relevance(item: dict[str, Any]) -> float:
        try:
            return float(item.get("relevance", 0))
        except (TypeError, ValueError):
            return 0.0

    linked_ids = {doc["id"] for doc in linked}
    matching = sorted(
        (
            item for item in articles
            if isinstance(item, dict)
            and item.get("id") not in linked_ids
            and _relevance(item) >= 0.6
        ),
        key=_relevance,
        reverse=True,
    )[:2]
    full_docs = await run_in_threadpool(
        knowledge_docs_by_ids,
        [item["id"] for item in matching],
    )
    official = [
        {
            "title": full_docs[item["id"]]["title"],
            "url": full_docs[item["id"]]["url"],
            "relevancia": _relevance(item),
            "por_que_corresponde": item.get("match_reason", ""),
            "passo_a_passo": full_docs[item["id"]]["body"][:6000],
        }
        for item in matching
        if item["id"] in full_docs
    ]

    if (
        not official
        and not linked
        and not articles
        and await run_in_threadpool(central_auto_search_enabled)
    ):
        # Sem análise (ex.: o Gemini falhou nela): procura na Central pelas
        # palavras-chave da transcrição e oferece os 2 primeiros artigos.
        text_value = f"{transcript}\n{payload.notes or row['notes']}"
        terms = local_central_terms(text_value)
        found = []

        if terms and await run_in_threadpool(central_local_first_enabled):
            found = await run_in_threadpool(local_central_search, terms, text_value, 2)

        if not found:
            found, _ = await search_and_store(terms[:2], per_term=3)
        official = [
            {
                "title": article["title"],
                "url": article["url"],
                "relevancia": "não avaliada (busca por palavras-chave)",
                "por_que_corresponde": (
                    "Encontrado pela busca automática por palavras-chave. "
                    "Use SOMENTE se corresponder ao problema do atendimento."
                ),
                "passo_a_passo": article["body"][:6000],
            }
            for article in found[:2]
        ]

    length_instruction = LENGTH_INSTRUCTIONS[payload.mode]

    prompt = sgd_instructions(length_instruction, module_choices()) + f"""
TRANSCRIÇÃO:
{transcript or '(sem transcrição automática)'}

ANÁLISE CONTEXTUAL E VISUAL:
{json.dumps(analysis, ensure_ascii=False)}

ARTIGOS DA CENTRAL INFORMADOS PELO TÉCNICO (usados no atendimento):
{json.dumps(linked, ensure_ascii=False) if linked else '(nenhum)'}

ARTIGOS OFICIAIS DA CENTRAL CORRESPONDENTES AO ATENDIMENTO:
{json.dumps(official, ensure_ascii=False) if official else '(nenhum)'}

OUTROS ARTIGOS RELACIONADOS (resumo):
{json.dumps(articles, ensure_ascii=False)}

NOTAS DO TÉCNICO:
{payload.notes or row['notes'] or '(nenhuma)'}
"""

    raw = await gemini_call(prompt, thinking=AI_THINKING_LEVEL, label="geração SGD", **SGD_CALL_OPTIONS)

    saved = await run_in_threadpool(
        save_generated_sgd,
        attendance_id,
        user,
        raw,
        f"Geração ({payload.mode})",
        f"mode={payload.mode}",
    )
    register, module, subject, question = (
        saved["registro"], saved["modulo"], saved["assunto"], saved["duvida"]
    )

    return {
        "registro": register,
        "modulo": module,
        "assunto": subject,
        "duvida": question,
        "model": _gemini_used_model.get() or await run_in_threadpool(gemini_model),
    }


@router.post("/api/attendances/{attendance_id}/validate")
async def validate_sgd(
    attendance_id: str,
    payload: ValidateInput,
    user: dict[str, str] = Depends(get_current_user),
):
    limit_ai_calls(user)
    row = await run_in_threadpool(editable_attendance_row, attendance_id, user)
    segments = await run_in_threadpool(load_segments, attendance_id)

    articles = safe_json(
        row["central_json"],
        [],
    )

    prompt = f"""
Valide o registro SGD abaixo usando APENAS os artigos
de referência fornecidos e as evidências transcritas.

Retorne JSON com:
status ("coerente", "revisar" ou "sem_base_suficiente"),
pontos_coerentes (array),
pontos_sem_evidencia (array),
divergencias_dos_artigos (array),
recomendacao.

Não considere um procedimento recomendado como se tivesse sido executado.
Se não houver artigos relacionados, declare sem base suficiente.
Não finja validação da Central oficial.

REGISTRO SGD:
{payload.sgd_text}

ARTIGOS LOCAIS IMPORTADOS:
{json.dumps(articles, ensure_ascii=False)}

TRANSCRIÇÃO:
{transcript_as_text(segments)}
"""

    raw = await gemini_call(prompt, thinking=AI_THINKING_LEVEL, label="validação", **SGD_CALL_OPTIONS)

    validation = extract_json(raw)

    await run_in_threadpool(
        write_audit,
        user["id"],
        "sgd_validated",
        attendance_id,
    )

    return {
        "validation": validation,
    }


_central_live_last: dict[str, float] = {}


@router.post("/api/attendances/{attendance_id}/central-live")
async def central_live_search(
    attendance_id: str,
    user: dict[str, str] = Depends(get_current_user),
):
    """Prévia durante o atendimento: busca na Central pelas palavras-chave da
    transcrição até agora, sem usar o Gemini. Guarda o que encontrar para a
    análise final."""
    row = await run_in_threadpool(editable_attendance_row, attendance_id, user)

    if not await run_in_threadpool(central_auto_search_enabled):
        return {"enabled": False, "terms": [], "articles": []}

    previous = safe_json(row["central_live_json"], [])

    # No máximo uma busca a cada 40 s por atendimento.
    now = time.monotonic()

    if now - _central_live_last.get(attendance_id, 0) < 40:
        return {"enabled": True, "terms": [], "articles": previous[:6], "skipped": True}

    _central_live_last[attendance_id] = now

    segments = await run_in_threadpool(load_segments, attendance_id)
    text_value = " ".join(seg.get("text", "") for seg in segments)[-8000:]
    terms = local_central_terms(text_value)

    if not terms:
        return {"enabled": True, "terms": [], "articles": previous[:6]}

    found, warning = await search_and_store(terms, per_term=5)

    merged: dict[int, dict[str, Any]] = {item["code"]: item for item in previous if isinstance(item, dict) and "code" in item}

    for article in found:
        entry = merged.setdefault(
            article["code"],
            {
                "code": article["code"],
                "id": article["doc_id"],
                "title": article["title"],
                "url": article["url"],
                "module": article["module"],
                "hits": 0,
            },
        )
        entry["hits"] += article["hits"]

    items = sorted(merged.values(), key=lambda a: -a["hits"])[:20]

    def _save() -> None:
        with db() as conn:
            conn.execute(
                "UPDATE attendances SET central_live_json = ? WHERE id = ?",
                (json.dumps(items, ensure_ascii=False), attendance_id),
            )

    await run_in_threadpool(_save)
    log.info("Central (prévia, sem IA): %s -> %d artigo(s)", terms, len(found))

    return {"enabled": True, "terms": terms, "articles": items[:6], "warning": warning}


@router.post("/api/attendances/{attendance_id}/central-links")
async def add_central_links(
    attendance_id: str,
    payload: CentralLinksInput,
    user: dict[str, str] = Depends(get_current_user),
):
    row = await run_in_threadpool(editable_attendance_row, attendance_id, user)
    codes = central_codes(payload.urls, limit=5)

    if not codes:
        raise HTTPException(
            status_code=400,
            detail=(
                "Cole um link de artigo da Central de Soluções "
                f"({CENTRAL_HOST}/central/faces/solucao.html?codigo=...)."
            ),
        )

    links = _attendance_links(row)
    errors = []

    for code in codes:
        try:
            article = await fetch_central_article(code)
        except HTTPException as exc:
            errors.append(str(exc.detail))
            continue

        await run_in_threadpool(upsert_central_doc, article)

        if article["url"] not in links:
            links.append(article["url"])

    links = links[:10]
    await run_in_threadpool(_save_attendance_links, attendance_id, links)

    return {
        "links": await run_in_threadpool(_links_summary, links),
        "errors": errors,
        "total": await run_in_threadpool(knowledge_count),
    }


@router.delete("/api/attendances/{attendance_id}/central-links")
def remove_central_link(
    attendance_id: str,
    url: str,
    user: dict[str, str] = Depends(get_current_user),
):
    row = editable_attendance_row(attendance_id, user)
    links = [link for link in _attendance_links(row) if link != url]
    _save_attendance_links(attendance_id, links)
    return {"links": _links_summary(links)}
