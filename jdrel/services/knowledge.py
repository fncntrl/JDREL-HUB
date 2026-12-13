"""Base de procedimentos: busca de texto completo (FTS5)."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from jdrel.database import db

STOPWORDS = {
    "a", "o", "as", "os", "de", "da", "do", "das", "dos",
    "e", "em", "no", "na", "nos", "nas", "um", "uma",
    "uns", "umas", "para", "por", "com", "sem", "que",
    "se", "ao", "aos", "foi", "ser", "ter", "tem",
    "tinha", "está", "esta", "estava", "cliente",
    "tecnico", "técnico", "sistema", "dominio",
    "domínio", "mais", "menos", "não", "sim", "como",
    "quando", "qual", "porque", "sobre", "durante",
    "após", "antes", "ele", "ela", "eles", "elas",
    "isso", "essa", "esse", "aqui", "ali", "vou",
    "pode", "pelo", "pela", "nosso", "nossa",
    "será", "estou", "estamos", "certo", "ok",
}


def search_tokens(query: str, max_tokens: int = 80) -> list[str]:
    """Palavras relevantes da consulta, sem stopwords, na ordem em que aparecem."""
    seen: dict[str, None] = {}

    for token in re.findall(r"[\wÀ-ÿ]{3,}", query.lower()):
        if token not in STOPWORDS and token not in seen:
            seen[token] = None

            if len(seen) >= max_tokens:
                break

    return list(seen)


def knowledge_candidates(
    query: str,
    limit: int = 20,
    fill: bool = True,
    central_only: bool = False,
) -> list[dict[str, Any]]:
    """Artigos candidatos via SQLite FTS5 (ranking BM25).

    Completa com os artigos mais recentes quando há menos resultados
    que o limite, como na versão anterior.
    """
    tokens = search_tokens(query)

    ranked: list[tuple[float, sqlite3.Row]] = []

    with db() as conn:
        if tokens:
            match_expr = " OR ".join(
                '"' + token.replace('"', "") + '"'
                for token in tokens
            )

            ranked = [
                (-row["score"], row)
                for row in conn.execute(
                    """
                    SELECT d.id, d.title, substr(d.body, 1, 4000) AS body,
                           d.url, d.source_name, d.module, d.module_id, d.code,
                           bm25(knowledge_fts, 10.0, 1.0) AS score
                    FROM knowledge_fts
                    JOIN knowledge_docs d ON d.rowid = knowledge_fts.rowid
                    WHERE knowledge_fts MATCH ?
                    """
                    + (" AND d.module_id IS NOT NULL" if central_only else "")
                    + """
                    ORDER BY score
                    LIMIT ?
                    """,
                    (match_expr, limit),
                ).fetchall()
            ]

        if fill and len(ranked) < limit:
            found = {row["id"] for _, row in ranked}

            extra = conn.execute(
                """
                SELECT id, title, substr(body, 1, 4000) AS body,
                       url, source_name, module, module_id, code
                FROM knowledge_docs
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit + len(found),),
            ).fetchall()

            for row in extra:
                if row["id"] not in found and len(ranked) < limit:
                    ranked.append((0.0, row))

    max_score = max(
        (score for score, _ in ranked),
        default=1,
    ) or 1

    return [
        {
            "id": doc["id"],
            "title": doc["title"],
            "body": re.sub(
                r"\s+",
                " ",
                doc["body"],
            ).strip()[:1800],
            "url": doc["url"],
            "source": doc["source_name"],
            "module": doc["module"],
            "code": doc["code"],
            "lexical_score": round(
                max(0.0, score) / max_score,
                3,
            ),
        }
        for score, doc in ranked
    ]


def knowledge_count() -> int:
    with db() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs"
            ).fetchone()[0]
        )


def knowledge_docs_by_ids(ids: list[str]) -> dict[str, sqlite3.Row]:
    if not ids:
        return {}

    with db() as conn:
        rows = conn.execute(
            f"SELECT id, title, body, url, source_name FROM knowledge_docs "
            f"WHERE id IN ({','.join('?' * len(ids))})",
            ids,
        ).fetchall()

    return {row["id"]: row for row in rows}


def _fts_match_expr(query: str) -> str:
    tokens = search_tokens(query, max_tokens=8) if query else []
    # Prefixo: "agent" também encontra "agente".
    return " AND ".join('"' + token.replace('"', "") + '"*' for token in tokens)
