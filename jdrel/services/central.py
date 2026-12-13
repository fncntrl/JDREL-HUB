"""Central de Soluções: leitura de artigos, busca online e na base local."""

from __future__ import annotations

import asyncio
import collections
import html
from html.parser import HTMLParser
import httpx
import json
import re
import sqlite3
import time
from typing import Any
import unicodedata
import uuid

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool

from jdrel.config import log, utc_now
from jdrel.database import db
from jdrel.http_client import get_http_client
from jdrel.services.gemini import extract_json, gemini_call
from jdrel.services.knowledge import knowledge_candidates, knowledge_docs_by_ids, search_tokens
from jdrel.settings_store import setting_get
from jdrel.utils import safe_json

# Os artigos da Central são páginas públicas no formato
# solucao.html?codigo=N. O servidor só aceita links desse host e monta a
# URL a partir do código (nunca busca uma URL arbitrária informada).
CENTRAL_HOST = "suporte.dominioatendimento.com"

CENTRAL_ARTICLE_URL = (
    f"https://{CENTRAL_HOST}/central/faces/solucao.html?codigo={{code}}"
)

CENTRAL_SOURCE_NAME = "Central de Soluções"


# Módulos da Central de Soluções (id usado no filtro da busca → nome).
CENTRAL_MODULES: dict[int, str] = {
    14: "Utilitários",
    13: "Folha",
    2: "Escrita",
    1: "Contabilidade",
    23: "Portal do Cliente",
    28: "Domínio Processos",
    29: "Domínio Messenger",
    41: "Contabilidade Digital",
    30: "Conta Digital",
    42: "Domínio Benefícios",
    44: "Domínio Cobranças",
    46: "Busca Convenções",
    25: "Área Técnica",
    3: "Honorários",
    26: "Importação Padrão",
    24: "Domínio Custos",
    27: "Portal do Empregado",
    5: "Patrimônio",
    12: "Processos",
    4: "Atualizar",
    8: "LALUR",
    10: "Registro",
    7: "Administrar",
    6: "Protocolo",
    9: "Auditoria",
    18: "Conteúdo",
    22: "Kolossus Auditor",
    19: "Busca NF-e",
    21: "Backup",
    17: "Geral",
}


# Módulos destacados no painel (os demais ficam em "Outros módulos").
CENTRAL_FEATURED_MODULES = [14, 13, 2, 1, 23, 28, 29]


def central_codes(text_value: str, limit: int = 30) -> list[int]:
    """Códigos de artigos em links da Central (outros sites são ignorados)."""
    codes: list[int] = []

    for match in re.finditer(r"https?://[^\s<>\"']+", text_value or ""):
        link = match.group(0)
        host = re.sub(r"^https?://", "", link).split("/", 1)[0].lower()

        if host != CENTRAL_HOST:
            continue

        code = re.search(r"[?&]codigo=(\d{1,7})\b", link)

        if code and int(code.group(1)) not in codes:
            codes.append(int(code.group(1)))

        if len(codes) >= limit:
            break

    return codes


def central_url(code: int) -> str:
    return CENTRAL_ARTICLE_URL.format(code=int(code))


class _CentralArticleParser(HTMLParser):
    """Extrai o texto do bloco id="solucao" até "Soluções Relacionadas"."""

    BLOCK_TAGS = {
        "p", "div", "br", "li", "ul", "ol", "tr", "table",
        "h1", "h2", "h3", "h4", "h5", "h6", "section",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0          # profundidade dentro do bloco do artigo
        self.skip = 0           # dentro de <script>/<style>
        self.ended = False      # chegou em "Soluções Relacionadas"
        self.parts: list[str] = []
        self.related: list[int] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)

        if self.depth == 0:
            if tag == "div" and attributes.get("id") == "solucao":
                self.depth = 1
            return

        if tag in {"script", "style"}:
            self.skip += 1

        if tag not in {"br", "img", "input", "hr", "meta", "link"}:
            self.depth += 1

        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

        if self.ended and tag == "a":
            code = re.search(r"codigo=(\d{1,7})", attributes.get("href") or "")

            if code and int(code.group(1)) not in self.related:
                self.related.append(int(code.group(1)))

    def handle_endtag(self, tag: str) -> None:
        if self.depth == 0:
            return

        if tag in {"script", "style"} and self.skip:
            self.skip -= 1

        if tag not in {"br", "img", "input", "hr", "meta", "link"}:
            self.depth -= 1

        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self.depth == 0 or self.skip:
            return

        if "Soluções Relacionadas" in data:
            self.ended = True

        if not self.ended:
            self.parts.append(data)


def parse_central_article(page: str) -> dict[str, Any]:
    parser = _CentralArticleParser()
    parser.feed(page)

    lines = [
        re.sub(r"[ \t\u00a0]+", " ", line).strip()
        for line in "".join(parser.parts).splitlines()
    ]
    lines = [line for line in lines if line]

    # Remove o convite do vídeo, que não faz parte do passo a passo.
    lines = [
        line for line in lines
        if not re.match(r"(?i)^(assista ao vídeo|passo$|abaixo!?$)", line)
    ]

    title = lines[0][:200] if lines else ""
    body = "\n".join(lines[1:]).strip()

    return {"title": title, "body": body, "related": parser.related[:10]}


async def fetch_central_article(code: int) -> dict[str, Any]:
    url = central_url(code)

    try:
        response = await get_http_client().get(
            url,
            headers={"User-Agent": "JDREL-HUB (suporte interno)"},
            timeout=20,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        log.warning("Central: falha ao abrir o artigo: %s", exc)
        raise HTTPException(
            status_code=502,
            detail="Não foi possível acessar a Central de Soluções agora. Tente de novo em instantes.",
        )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"A Central respondeu com erro {response.status_code}.",
        )

    article = parse_central_article(response.text)

    if len(article["body"]) < 80 or not article["title"]:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Artigo {code} não encontrado na Central "
                "ou o conteúdo exige login."
            ),
        )

    return {**article, "url": url, "code": code}


def _upsert_central_doc(conn: sqlite3.Connection, article: dict[str, Any]) -> str:
    module = article.get("module") or None
    module_id = article.get("module_id")
    code = article.get("code")
    existing = conn.execute(
        "SELECT id FROM knowledge_docs WHERE url = ?",
        (article["url"],),
    ).fetchone()

    if existing:
        # Mantém o módulo já conhecido quando a origem não informa
        # (ex.: artigo lido direto pela página da solução).
        conn.execute(
            """
            UPDATE knowledge_docs
            SET title = ?, body = ?, source_name = ?, created_at = ?,
                module = COALESCE(?, module),
                module_id = COALESCE(?, module_id),
                code = COALESCE(?, code)
            WHERE id = ?
            """,
            (
                article["title"],
                article["body"][:100000],
                CENTRAL_SOURCE_NAME,
                utc_now(),
                module,
                module_id,
                code,
                existing["id"],
            ),
        )
        return str(existing["id"])

    doc_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO knowledge_docs(
            id, title, body, url, source_name, created_at,
            module, module_id, code
        )
        VALUES(?,?,?,?,?,?,?,?,?)
        """,
        (
            doc_id,
            article["title"],
            article["body"][:100000],
            article["url"],
            CENTRAL_SOURCE_NAME,
            utc_now(),
            module,
            module_id,
            code,
        ),
    )
    return doc_id


def upsert_central_doc(article: dict[str, Any]) -> str:
    """Grava (ou atualiza) o artigo na base local. Retorna o id."""
    with db() as conn:
        return _upsert_central_doc(conn, article)


def upsert_central_docs(articles: list[dict[str, Any]]) -> int:
    """Grava uma página inteira de artigos numa única transação."""
    with db() as conn:
        for article in articles:
            _upsert_central_doc(conn, article)

    return len(articles)


# ------------------------------------------------------------
# Busca automática na Central (mesma pesquisa da caixa
# "Qual sua dúvida?" do site). Os resultados já trazem o texto
# completo de cada solução.
# ------------------------------------------------------------
CENTRAL_SEARCH_URL = f"https://{CENTRAL_HOST}/central/faces/JSFInvoke.html"

CENTRAL_SEARCH_TTL = 3600

_central_search_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def central_auto_search_enabled() -> bool:
    return setting_get("CENTRAL_AUTO_SEARCH", "1") != "0"


def _first(value: Any) -> Any:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _plain_text(value: Any) -> str:
    parts = value if isinstance(value, list) else [value]
    text_value = " ".join(str(part) for part in parts if part)
    text_value = re.sub(r"<[^>]+>", " ", text_value)
    return re.sub(r"\s+", " ", html.unescape(text_value)).strip()


def parse_central_search(payload: str) -> list[dict[str, Any]]:
    """Converte a resposta XML/JSON (formato Solr) em artigos."""
    return parse_central_response(payload)[0]


def parse_central_response(payload: str) -> tuple[list[dict[str, Any]], int]:
    """Artigos da resposta + total de resultados (numFound)."""
    match = re.search(r"<value>(.*)</value>", payload, re.S)

    if not match:
        raise ValueError(payload.strip()[:200] or "resposta vazia")

    raw = match.group(1).strip()

    if raw.startswith("<![CDATA["):
        raw = raw[9:]
        raw = raw[:-3] if raw.endswith("]]>") else raw
    else:
        raw = html.unescape(raw)

    data = json.loads(raw)
    response_data = data.get("response") or {}
    docs = response_data.get("docs") or []
    total = int(response_data.get("numFound") or 0)
    articles = []

    for doc in docs:
        code = _first(doc.get("idSolucaoIntSGD"))

        if code is None:
            found = re.match(r"#(\d+)", str(doc.get("id", "")))
            code = found.group(1) if found else None

        try:
            code = int(code)
        except (TypeError, ValueError):
            continue

        title = _plain_text(_first(doc.get("titulo")))
        body = _plain_text(doc.get("descricaoSolucao"))

        if not title or len(body) < 40:
            continue

        module_raw = _plain_text(_first(doc.get("moduloSolucaoDescricao")))
        module_match = re.match(r"^\[(\d+)\]\s*", module_raw)
        module = module_raw[module_match.end():] if module_match else module_raw
        module_id = int(module_match.group(1)) if module_match else None

        if module_id is None:
            try:
                module_id = int(_first(doc.get("moduloSolucao")))
            except (TypeError, ValueError):
                module_id = None

        if module_id in CENTRAL_MODULES and not module:
            module = CENTRAL_MODULES[module_id]

        articles.append(
            {
                "code": code,
                "title": title,
                "body": body,
                "summary": _plain_text(doc.get("resumo"))[:1200],
                "module": module,
                "module_id": module_id,
                "topic": _plain_text(_first(doc.get("descricaoSolucaoTopicoSGD"))),
                "url": central_url(code),
            }
        )

    return articles, total


async def central_request(
    params: dict[str, Any],
    timeout: float = 15,
) -> tuple[list[dict[str, Any]], int]:
    """Chama a pesquisa da Central. Erros sobem como RuntimeError."""
    try:
        response = await get_http_client().post(
            CENTRAL_SEARCH_URL,
            data={
                "valueEL": "centralSolucoes.getSolucoes",
                "value": json.dumps(params, ensure_ascii=False),
            },
            headers={
                "User-Agent": "JDREL-HUB (suporte interno)",
                "Referer": (
                    f"https://{CENTRAL_HOST}/central/faces/"
                    "central-solucoes-resultados.html"
                ),
            },
            timeout=timeout,
        )
        response.raise_for_status()
        return parse_central_response(response.text)
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError(f"Central de Soluções indisponível: {str(exc)[:160]}") from exc


async def search_central(term: str, rows: int = 8) -> list[dict[str, Any]]:
    """Pesquisa na Central. Erros sobem como RuntimeError (quem chama trata)."""
    term = " ".join(term.split())[:150]

    if len(term) < 3:
        return []

    key = f"{term.lower()}|{rows}"
    cached = _central_search_cache.get(key)

    if cached and time.monotonic() - cached[0] < CENTRAL_SEARCH_TTL:
        return cached[1]

    params = {
        "palavraChave": term,
        "numeroPagina": "1",
        "linhasPorPagina": rows,
        "modulosSolucoes": "",
        "topicosTelefonia": "",
        "idTelaContabil": "",
        "isBuscarModuloGeral": True,
        "codigoSolucoesVinculadaMensagemErro": "",
        "areaTecnica": "false",
        "origem": "0",
        "visivelEm": "1,2",
    }

    articles, _total = await central_request(params)

    if len(_central_search_cache) > 500:
        _central_search_cache.clear()

    _central_search_cache[key] = (time.monotonic(), articles)

    return articles


async def central_search_terms(transcript: str, notes: str) -> list[str]:
    """Pede ao Gemini até 3 termos curtos para pesquisar na Central."""
    prompt = f"""
Você ajuda técnicos de suporte do sistema contábil Domínio (Thomson Reuters),
incluindo Onvio, Folha, Escrita Fiscal, Contabilidade e afins.

Leia o atendimento abaixo e crie até 3 termos de pesquisa para encontrar,
na Central de Soluções, o artigo que resolve o problema do cliente.

Regras:
- Cada termo deve ter de 2 a 8 palavras, no vocabulário do sistema
  (ex.: "vincular usuário onvio", "rescisão complementar folha",
  "erro ao gerar SPED fiscal").
- Se uma mensagem de erro foi dita ou lida, use um trecho dela como termo.
- O primeiro termo é o mais provável. Não repita termos.
- Responda SOMENTE com JSON: {{"termos": ["...", "..."]}}

TRANSCRIÇÃO:
{transcript[:8000] or '(sem transcrição)'}

NOTAS DO TÉCNICO:
{notes[:2000] or '(nenhuma)'}
"""

    data = extract_json(
        await gemini_call(
            prompt,
            thinking="low",
            label="termos da Central",
            timeout=25,
            max_models=2,
        )
    )
    terms = data.get("termos", []) if isinstance(data, dict) else []
    clean: list[str] = []

    for term in terms if isinstance(terms, list) else []:
        term = " ".join(str(term).split())[:150]

        if len(term) >= 3 and term.lower() not in {t.lower() for t in clean}:
            clean.append(term)

    return clean[:3]


async def central_candidates(
    transcript: str,
    notes: str,
    live_items: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[dict[str, Any]], str]:
    """Termos usados, artigos da Central (já gravados na base) e aviso.

    Com a base local da Central importada, busca primeiro nela (sem IA e
    sem internet). Só recorre aos termos do Gemini e à Central online
    quando a busca local não encontra o suficiente. Os artigos achados
    durante o atendimento (prévia) também entram."""
    warning = ""
    text_value = f"{transcript}\n{notes}"
    terms: list[str] = []
    found: list[dict[str, Any]] = []
    local_first = await run_in_threadpool(central_local_first_enabled)

    if local_first:
        started = time.monotonic()
        terms = local_central_terms(text_value)

        if terms:
            found = await run_in_threadpool(local_central_search, terms, text_value)

        if local_search_is_weak(found):
            # Termos pouco claros na transcrição: o Gemini sugere outros,
            # que também são procurados primeiro na base local.
            gemini_terms = await _gemini_terms_safe(transcript, notes)

            if gemini_terms:
                terms = list(dict.fromkeys([*gemini_terms, *terms]))[:6]
                found = await run_in_threadpool(local_central_search, terms, text_value)

        log.info(
            "Base local: %d termo(s), %d artigo(s) em %.2f s %s",
            len(terms),
            len(found),
            time.monotonic() - started,
            terms,
        )

    if len(found) < 2:
        if not terms:
            terms = await _gemini_terms_safe(transcript, notes)

        if not terms:
            terms = local_central_terms(text_value)

        started = time.monotonic()
        online, search_warning = await search_and_store(terms)
        warning = search_warning or warning
        known_ids = {article["doc_id"] for article in found}
        found += [article for article in online if article["doc_id"] not in known_ids]

        log.info(
            "Central online: %d termo(s), %d artigo(s) em %.1f s %s",
            len(terms),
            len(online),
            time.monotonic() - started,
            terms,
        )

    candidates = [
        {
            "id": article["doc_id"],
            "title": article["title"],
            "body": article["body"][:5000],
            "url": article["url"],
            "source": CENTRAL_SOURCE_NAME,
            "module": article["module"],
            "origem": "Central de Soluções",
        }
        for article in found[:8]
    ]

    # Artigos que apareceram na prévia durante o atendimento.
    known = {item["id"] for item in candidates}
    live_ids = [
        item["id"] for item in (live_items or [])[:8]
        if isinstance(item, dict) and item.get("id") and item["id"] not in known
    ]
    live_docs = await run_in_threadpool(knowledge_docs_by_ids, live_ids)

    for doc_id in live_ids:
        doc = live_docs.get(doc_id)

        if doc:
            candidates.append(
                {
                    "id": doc["id"],
                    "title": doc["title"],
                    "body": doc["body"][:2500],
                    "url": doc["url"],
                    "source": CENTRAL_SOURCE_NAME,
                    "origem": "Central de Soluções (encontrado durante o atendimento)",
                }
            )

    return terms, candidates, warning


def central_local_first_enabled() -> bool:
    """Busca primeiro na base local quando ela já tem artigos da Central."""
    if setting_get("CENTRAL_LOCAL_FIRST", "1") == "0":
        return False

    with db() as conn:
        return conn.execute(
            "SELECT 1 FROM knowledge_docs WHERE module_id IS NOT NULL LIMIT 1"
        ).fetchone() is not None


async def _gemini_terms_safe(transcript: str, notes: str) -> list[str]:
    try:
        return await central_search_terms(transcript, notes)
    except Exception as exc:  # Gemini sobrecarregado ou resposta inesperada
        detail = getattr(exc, "detail", None) or str(exc)
        log.warning("Termos da Central pelo Gemini falharam: %s", str(detail)[:200])
        return []


def local_central_search(
    terms: list[str],
    text_value: str = "",
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Procura os termos na base local da Central (FTS, sem internet).

    Mesmo formato de `search_and_store`: os artigos que aparecem em mais
    termos e em posições melhores ficam na frente. Um termo só conta se
    o título ou o texto tiver todas as palavras dele."""
    found: dict[str, dict[str, Any]] = {}

    with db() as conn:
        for term in terms[:6]:
            tokens = search_tokens(term, max_tokens=6)

            if not tokens:
                continue

            match_expr = " AND ".join(
                '"' + token.replace('"', "") + '"' for token in tokens
            )
            rows = conn.execute(
                """
                SELECT d.id, d.title, d.body, d.url, d.module, d.code
                FROM knowledge_fts
                JOIN knowledge_docs d ON d.rowid = knowledge_fts.rowid
                WHERE knowledge_fts MATCH ? AND d.module_id IS NOT NULL
                ORDER BY bm25(knowledge_fts, 10.0, 1.0)
                LIMIT 6
                """,
                (match_expr,),
            ).fetchall()

            for position, row in enumerate(rows):
                entry = found.setdefault(
                    row["id"],
                    {
                        "doc_id": row["id"],
                        "title": row["title"],
                        "body": row["body"],
                        "url": row["url"],
                        "module": row["module"] or "",
                        "code": row["code"],
                        "hits": 0,
                        "rank": position,
                        "score": 0.0,
                    },
                )
                entry["hits"] += 1
                entry["rank"] = min(entry["rank"], position)
                entry["score"] += 1 / (2 + position)

    # A transcrição inteira desempata (soma para quem também aparece
    # entre os primeiros por ela).
    if found and text_value:
        for position, doc in enumerate(
            knowledge_candidates(text_value, limit=10, fill=False, central_only=True)
        ):
            if doc["id"] in found:
                found[doc["id"]]["hits"] += 1
                found[doc["id"]]["score"] += 0.5 / (2 + position)

    ordered = sorted(found.values(), key=lambda a: (-a["score"], a["rank"]))
    return ordered[:limit]


def local_search_is_weak(found: list[dict[str, Any]]) -> bool:
    """Nenhum artigo confirmado por pelo menos duas buscas."""
    return not any(article["hits"] >= 2 for article in found)


# ------------------------------------------------------------
# Termos de busca SEM IA: vocabulário do sistema Domínio encontrado na
# transcrição + verbos de ação + trechos de mensagens de erro. Usado durante
# o atendimento (prévia) e quando o Gemini não responde.
# ------------------------------------------------------------
CENTRAL_PHRASES = [
    "agente de comunicação", "rescisão complementar", "folha complementar",
    "férias coletivas", "cfop", "cst", "inventário", "bloco k",
    "onvio processos", "onvio", "portal do cliente",
    "domínio web", "domínio atendimento", "folha de pagamento", "rescisão",
    "férias", "décimo terceiro", "13º salário", "esocial", "fgts digital",
    "fgts", "inss", "irrf", "dctfweb", "efd reinf", "reinf", "dirf", "gfip",
    "sped fiscal", "sped contribuições", "sped contábil", "ecd", "ecf",
    "escrita fiscal", "nota fiscal", "nfe", "nfse", "nfc-e", "cte",
    "importação", "importação padrão", "contabilidade", "lalur", "patrimônio",
    "honorários", "simples nacional", "pgdas", "defis", "das", "apuração",
    "balancete", "dre", "conciliação", "lançamentos", "plano de contas",
    "centro de custo", "certificado digital", "backup", "atualização",
    "banco de dados", "servidor", "licença", "permissões", "usuário gerente",
    "usuário", "senha", "empresa", "cadastro", "relatório", "guia",
    "pró-labore", "adiantamento", "admissão", "afastamento", "ponto",
    "integração contábil", "messenger", "kit", "auditoria",
]

CENTRAL_ACTIONS = [
    "vincular", "desvincular", "cadastrar", "registrar", "gerar", "calcular",
    "recalcular", "importar", "exportar", "enviar", "transmitir", "emitir",
    "excluir", "estornar", "configurar", "iniciar", "reiniciar", "parar",
    "instalar", "atualizar", "restaurar", "integrar", "conectar", "acessar",
    "liberar", "bloquear", "alterar", "corrigir", "imprimir", "fechar",
    "reabrir", "validar",
]

_STOPWORDS = set(
    """a o os as um uma uns umas de do da dos das no na nos nas em por para
    pra pro com sem que se e é ou mas mais menos muito pouco já ainda não sim
    eu tu ele ela nós vocês eles elas me te lhe isso isto aquilo esse essa
    este esta aqui ali lá então tá ta né aí ah oi olá bom boa dia tarde noite
    obrigado obrigada certo ok beleza vou vai vamos foi ser está estava tem
    tinha ter fazer faz fiz deu dá pode posso consegue consigo quando onde
    como qual quais porque porquê agora depois antes também só sobre até
    pessoal cliente técnico gente coisa tudo nada algum alguma meu minha seu
    sua nosso nossa ver vê olha olhar clicar clica aparece aparecendo você
    voce otimo ótimo bem tudo legal perfeito entendi entendo certinho
    favor exemplo dizer falar falou""".split()
)


def _fold(text_value: str) -> str:
    """Minúsculas e sem acentos, para comparar termos."""
    text_value = unicodedata.normalize("NFD", text_value.lower())
    return "".join(ch for ch in text_value if unicodedata.category(ch) != "Mn")


def local_central_terms(text_value: str, limit: int = 4) -> list[str]:
    folded = _fold(text_value or "")

    if len(folded.strip()) < 10:
        return []

    def count(phrase: str) -> int:
        return len(re.findall(r"\b" + re.escape(_fold(phrase)) + r"\b", folded))

    phrases = sorted(
        ((count(p), p) for p in CENTRAL_PHRASES),
        key=lambda item: -item[0],
    )
    phrases = [p for n, p in phrases if n]

    # Não usa uma frase que já está contida em outra encontrada
    # (ex.: "onvio" quando "onvio processos" já entrou).
    # e prefere a frase mais específica ("rescisão complementar" em vez
    # de "rescisão").
    distinct = [
        phrase for phrase in phrases
        if not any(
            _fold(phrase) != _fold(other) and _fold(phrase) in _fold(other)
            for other in phrases
        )
    ]

    actions = sorted(
        ((count(a), a) for a in CENTRAL_ACTIONS),
        key=lambda item: -item[0],
    )
    actions = [a for n, a in actions if n]

    terms: list[str] = []

    # 1) Trecho de mensagem de erro dita ou lida (o que vem depois de
    #    "mensagem/aviso"; só depois o que vem depois de "erro").
    for pattern in (
        r"(?:mensagem|aviso|alerta)\s*(?:de erro)?\s*(?:dizendo|que diz|:)?\s*[\"'“]?([^.!?\"”\n]{8,90})",
        r"\berro\s*(?::|dizendo|que diz)\s*[\"'“]?([^.!?\"”\n]{8,90})",
        r"\berro\b[^.!?\n]{0,40}?\bdiz(?:endo)?\s+que\s+([^.!?\"”\n]{8,90})",
    ):
        match = re.search(pattern, text_value or "", re.I)

        if match:
            words = match.group(1).split()[:8]

            if len(words) >= 3:
                terms.append(" ".join(words))
                break

    # Códigos de registro/campo citados (C170, 0200, M400, S-1200...):
    # identificam o artigo melhor que qualquer outra palavra.
    codes: list[str] = []

    for code in re.findall(r"\b([A-Za-z]-?\d{3,4}|\d{4})\b", text_value or ""):
        code = code.upper()

        if code not in codes and not re.fullmatch(r"(19|20)\d\d", code):
            codes.append(code)

    if codes:
        context = distinct[0] if distinct else ""
        terms.insert(0, f"{codes[0]} {context}".strip())

        if len(codes) > 1:
            terms.insert(1, f"{codes[0]} {codes[1]}")

    # 2) Assunto principal + ação mais citada; 3) segundo assunto.
    if distinct:
        main = distinct[0]
        terms.append(f"{actions[0]} {main}" if actions else main)

        if len(distinct) > 1:
            second = distinct[1]
            terms.append(f"{main} {second}")

    # 4) Sem vocabulário conhecido: palavras mais frequentes.
    if not terms:
        words = [
            w for w in re.findall(r"[a-z0-9]{4,}", folded)
            if w not in _STOPWORDS
        ]
        common = [w for w, _ in collections.Counter(words).most_common(4)]

        if len(common) >= 3:
            terms.append(" ".join(common))

    unique: list[str] = []

    for term in terms:
        if _fold(term) not in {_fold(t) for t in unique}:
            unique.append(term)

    return unique[:limit]


async def search_and_store(terms: list[str], per_term: int = 8) -> tuple[list[dict[str, Any]], str]:
    """Pesquisa os termos na Central e grava os artigos na base local."""
    found: dict[int, dict[str, Any]] = {}
    warning = ""

    for term in terms:
        try:
            results = await search_central(term, rows=per_term)
        except RuntimeError as exc:
            warning = str(exc)
            continue

        for position, article in enumerate(results):
            entry = found.setdefault(article["code"], {**article, "hits": 0, "rank": position})
            entry["hits"] += 1
            entry["rank"] = min(entry["rank"], position)

        await asyncio.sleep(0.3)  # gentileza com o servidor da Central

    ordered = sorted(found.values(), key=lambda a: (-a["hits"], a["rank"]))

    for article in ordered:
        article["doc_id"] = await run_in_threadpool(upsert_central_doc, article)

    return ordered, warning


def linked_central_docs(
    links: list[str],
    body_chars: int = 6000,
) -> list[dict[str, Any]]:
    """Artigos que o técnico informou no atendimento, lidos da base local."""
    if not links:
        return []

    with db() as conn:
        rows = conn.execute(
            f"""
            SELECT id, title, body, url, source_name
            FROM knowledge_docs
            WHERE url IN ({",".join("?" * len(links))})
            """,
            links,
        ).fetchall()

    by_url = {row["url"]: row for row in rows}

    return [
        {
            "id": by_url[link]["id"],
            "title": by_url[link]["title"],
            "body": by_url[link]["body"][:body_chars],
            "url": link,
            "source": by_url[link]["source_name"],
            "informado_pelo_tecnico": True,
        }
        for link in links
        if link in by_url
    ]


def _attendance_links(row: sqlite3.Row) -> list[str]:
    links = safe_json(row["central_links"], [])
    return [str(link) for link in links if isinstance(link, str)]


def _save_attendance_links(attendance_id: str, links: list[str]) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE attendances SET central_links = ? WHERE id = ?",
            (json.dumps(links), attendance_id),
        )


def _links_summary(links: list[str]) -> list[dict[str, str]]:
    docs = {doc["url"]: doc for doc in linked_central_docs(links, body_chars=0)}
    return [
        {"url": link, "title": docs[link]["title"] if link in docs else link}
        for link in links
    ]
