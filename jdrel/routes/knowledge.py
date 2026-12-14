"""Rotas da base de procedimentos e da importação da Central."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
from typing import Any
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool

from jdrel.config import utc_now
from jdrel.database import db, write_audit
from jdrel.deps import require_admin
from jdrel.http_client import get_http_client
from jdrel.schemas import CentralLinksInput, KnowledgeArticleInput
from jdrel.services.central import CENTRAL_FEATURED_MODULES, CENTRAL_HOST, CENTRAL_MODULES, central_codes, central_url, fetch_central_article, upsert_central_doc
from jdrel.services.central_import import current_import, import_running, start_import
from jdrel.services.knowledge import _fts_match_expr, knowledge_count

router = APIRouter()


@router.post("/api/admin/knowledge/import")
def import_knowledge(
    file: UploadFile = File(...),
    admin: dict[str, str] = Depends(require_admin),
):
    name = (
        file.filename or "base.txt"
    ).lower()

    if not name.endswith(
        (".txt", ".md", ".json")
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Importe somente arquivos .txt, .md ou .json."
            ),
        )

    # Lê no máximo 5 MB + 1 byte, sem carregar arquivos maiores inteiros.
    data = file.file.read(5 * 1024 * 1024 + 1)

    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=(
                "O arquivo de conhecimento deve ter no máximo 5 MB."
            ),
        )

    text_value = data.decode(
        "utf-8-sig",
        errors="replace",
    )

    documents: list[dict[str, str]] = []

    if name.endswith(".json"):
        try:
            parsed = json.loads(text_value)

            if isinstance(parsed, dict):
                parsed = parsed.get(
                    "articles",
                    [parsed],
                )

            for item in (
                parsed
                if isinstance(parsed, list)
                else []
            ):
                if (
                    isinstance(item, dict)
                    and (
                        item.get("body")
                        or item.get("content")
                    )
                ):
                    documents.append(
                        {
                            "title": str(
                                item.get("title")
                                or item.get("name")
                                or "Artigo importado"
                            ),
                            "body": str(
                                item.get("body")
                                or item.get("content")
                            ),
                            "url": str(
                                item.get("url")
                                or item.get("link")
                                or ""
                            ),
                        }
                    )

        except json.JSONDecodeError:
            raise HTTPException(
                status_code=400,
                detail=(
                    "JSON inválido. Use uma lista de objetos "
                    "com title, body e url opcional."
                ),
            )

    else:
        headings = list(
            re.finditer(
                r"(?m)^#{1,3}\s+(.+?)\s*$",
                text_value,
            )
        )

        if headings:
            for idx, match in enumerate(headings):
                body_start = match.end()

                body_end = (
                    headings[idx + 1].start()
                    if idx + 1 < len(headings)
                    else len(text_value)
                )

                body = text_value[
                    body_start:body_end
                ].strip()

                if body:
                    documents.append(
                        {
                            "title": match.group(1).strip()[:200],
                            "body": body,
                            "url": "",
                        }
                    )

        elif text_value.strip():
            documents = [
                {
                    "title": Path(
                        file.filename or "Base importada"
                    ).stem,
                    "body": text_value.strip(),
                    "url": "",
                }
            ]

    if not documents:
        raise HTTPException(
            status_code=400,
            detail=(
                "Não encontrei artigos com conteúdo nesse arquivo."
            ),
        )

    with db() as conn:
        for item in documents:
            conn.execute(
                """
                INSERT INTO knowledge_docs(
                    id, title, body, url, source_name, created_at
                )
                VALUES(?,?,?,?,?,?)
                """,
                (
                    str(uuid.uuid4()),
                    item["title"][:200],
                    item["body"][:100000],
                    item["url"][:1000],
                    file.filename or "Importação",
                    utc_now(),
                ),
            )

    write_audit(
        admin["id"],
        "knowledge_imported",
        detail=(
            f"{len(documents)} artigos de {file.filename}"
        ),
    )

    return {
        "ok": True,
        "imported": len(documents),
        "total": knowledge_count(),
        "source": file.filename,
    }


@router.post("/api/admin/knowledge/central")
async def import_central_links(
    payload: CentralLinksInput,
    admin: dict[str, str] = Depends(require_admin),
):
    codes = central_codes(payload.urls, limit=30)

    if not codes:
        raise HTTPException(
            status_code=400,
            detail=(
                "Nenhum link válido da Central. Use links como "
                f"https://{CENTRAL_HOST}/central/faces/solucao.html?codigo=6111"
            ),
        )

    results = []

    for index, code in enumerate(codes):
        if index:
            await asyncio.sleep(1)  # uma página por vez, sem sobrecarregar a Central

        try:
            article = await fetch_central_article(code)
            await run_in_threadpool(upsert_central_doc, article)
            results.append(
                {"code": code, "ok": True, "title": article["title"], "url": article["url"]}
            )
        except HTTPException as exc:
            results.append(
                {"code": code, "ok": False, "error": str(exc.detail), "url": central_url(code)}
            )

    await run_in_threadpool(
        write_audit,
        admin["id"],
        "knowledge_central_imported",
        None,
        f"{sum(item['ok'] for item in results)}/{len(results)} artigos",
    )

    return {
        "results": results,
        "imported": sum(item["ok"] for item in results),
        "total": await run_in_threadpool(knowledge_count),
    }


@router.post("/api/admin/knowledge/add")
def add_knowledge_article(
    payload: KnowledgeArticleInput,
    admin: dict[str, str] = Depends(require_admin),
):
    url = payload.url.strip()

    if url and not url.startswith(("https://", "http://")):
        raise HTTPException(
            status_code=400,
            detail="O link do artigo deve começar com https://",
        )

    doc_id = str(uuid.uuid4())

    with db() as conn:
        conn.execute(
            """
            INSERT INTO knowledge_docs(
                id, title, body, url, source_name, created_at
            )
            VALUES(?,?,?,?,?,?)
            """,
            (
                doc_id,
                payload.title.strip(),
                payload.body.strip(),
                url,
                "Central de Soluções (cadastro manual)",
                utc_now(),
            ),
        )

    write_audit(
        admin["id"],
        "knowledge_added",
        detail=payload.title.strip()[:200],
    )

    return {"ok": True, "id": doc_id, "total": knowledge_count()}


@router.get("/api/knowledge/modules")
def knowledge_modules(
    user: dict[str, str] = Depends(require_admin),
):
    """Quantidade de artigos da base por módulo da Central (só no painel do
    administrador; a IA continua consultando a base na análise)."""
    with db() as conn:
        rows = conn.execute(
            """
            SELECT module_id, MAX(module) AS module, COUNT(*) AS count
            FROM knowledge_docs
            GROUP BY module_id
            """
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()[0]

    items = []
    other = 0

    for row in rows:
        if row["module_id"] is None:
            other += row["count"]
            continue

        items.append(
            {
                "module_id": row["module_id"],
                "module": CENTRAL_MODULES.get(row["module_id"]) or row["module"] or f"Módulo {row['module_id']}",
                "count": row["count"],
            }
        )

    order = {mid: i for i, mid in enumerate(CENTRAL_FEATURED_MODULES)}
    items.sort(key=lambda m: (order.get(m["module_id"], 99), m["module"]))

    if other:
        items.append({"module_id": 0, "module": "Outros / sem módulo", "count": other})

    return {"items": items, "total": total}


@router.get("/api/knowledge")
def list_public_knowledge(
    module_id: int | None = None,
    q: str = "",
    page: int = 1,
    user: dict[str, str] = Depends(require_admin),
):
    """Artigos da base, por módulo (0 = sem módulo) e/ou busca, paginados."""
    page = max(1, page)
    per_page = 50
    where = []
    params: list[Any] = []

    if module_id is not None:
        if module_id == 0:
            where.append("d.module_id IS NULL")
        else:
            where.append("d.module_id = ?")
            params.append(module_id)

    match_expr = _fts_match_expr(q.strip()[:200])

    if q.strip() and not match_expr:
        return {"items": [], "total": 0, "page": page, "per_page": per_page}

    with db() as conn:
        if match_expr:
            base = (
                "FROM knowledge_fts JOIN knowledge_docs d "
                "ON d.rowid = knowledge_fts.rowid WHERE knowledge_fts MATCH ?"
            )
            base_params: list[Any] = [match_expr]
            order_by = "ORDER BY bm25(knowledge_fts)"
        else:
            base = "FROM knowledge_docs d WHERE 1 = 1"
            base_params = []
            order_by = "ORDER BY d.module_id IS NULL, d.code DESC, d.created_at DESC"

        for clause in where:
            base += f" AND {clause}"

        all_params = base_params + params
        total = conn.execute(f"SELECT COUNT(*) {base}", all_params).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT d.id, d.title, d.url, d.source_name, d.created_at,
                   d.module, d.module_id, d.code
            {base}
            {order_by}
            LIMIT ? OFFSET ?
            """,
            all_params + [per_page, (page - 1) * per_page],
        ).fetchall()

    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "page": page,
        "per_page": per_page,
    }


@router.get("/api/admin/central/modules")
def central_modules_status(
    admin: dict[str, str] = Depends(require_admin),
):
    running = import_running()
    current = current_import()

    with db() as conn:
        imports = {
            row["module_id"]: dict(row)
            for row in conn.execute("SELECT * FROM central_module_imports").fetchall()
        }
        counts = {
            row["module_id"]: row["count"]
            for row in conn.execute(
                "SELECT module_id, COUNT(*) AS count FROM knowledge_docs "
                "WHERE module_id IS NOT NULL GROUP BY module_id"
            ).fetchall()
        }

        # Importação interrompida (ex.: servidor reiniciado no meio).
        for module_id, item in imports.items():
            if item["status"] == "running" and not (running and current == module_id):
                item["status"] = "error"
                item["error"] = "Importação interrompida. Clique em Atualizar para continuar."
                conn.execute(
                    "UPDATE central_module_imports SET status = 'error', error = ? WHERE module_id = ?",
                    (item["error"], module_id),
                )

    items = []

    for module_id, name in CENTRAL_MODULES.items():
        info = imports.get(module_id, {})
        items.append(
            {
                "module_id": module_id,
                "module": name,
                "featured": module_id in CENTRAL_FEATURED_MODULES,
                "local_count": counts.get(module_id, 0),
                "status": info.get("status", "idle"),
                "total": info.get("total", 0),
                "imported": info.get("imported", 0),
                "error": info.get("error", ""),
                "finished_at": info.get("finished_at"),
            }
        )

    return {"items": items, "running": current}


@router.post("/api/admin/central/modules/{module_id}/import")
async def central_module_import(
    module_id: int,
    admin: dict[str, str] = Depends(require_admin),
):
    if module_id not in CENTRAL_MODULES:
        raise HTTPException(status_code=404, detail="Módulo não encontrado.")

    if import_running():
        current = CENTRAL_MODULES.get(current_import() or 0, "outro módulo")
        raise HTTPException(
            status_code=409,
            detail=f"Já existe uma importação em andamento ({current}). Aguarde terminar.",
        )

    get_http_client()
    start_import(module_id, admin["id"])

    return {"ok": True, "module_id": module_id, "module": CENTRAL_MODULES[module_id]}


@router.delete("/api/admin/central/modules/{module_id}/docs")
def central_module_delete_docs(
    module_id: int,
    admin: dict[str, str] = Depends(require_admin),
):
    if current_import() == module_id:
        raise HTTPException(status_code=409, detail="Aguarde a importação deste módulo terminar.")

    with db() as conn:
        if module_id == 0:
            result = conn.execute("DELETE FROM knowledge_docs WHERE module_id IS NULL")
        else:
            result = conn.execute("DELETE FROM knowledge_docs WHERE module_id = ?", (module_id,))
            conn.execute("DELETE FROM central_module_imports WHERE module_id = ?", (module_id,))

    write_audit(
        admin["id"],
        "central_module_docs_deleted",
        detail=f"{CENTRAL_MODULES.get(module_id, module_id)}: {result.rowcount} artigos",
    )

    return {"ok": True, "deleted": result.rowcount}


@router.get("/api/admin/knowledge")
def list_knowledge(
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT id, title, url, source_name, created_at
            FROM knowledge_docs
            ORDER BY created_at DESC
            LIMIT 100
            """
        ).fetchall()

    return {
        "items": [
            dict(row)
            for row in rows
        ]
    }


@router.delete("/api/admin/knowledge/{doc_id}")
def delete_knowledge(
    doc_id: str,
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        result = conn.execute(
            "DELETE FROM knowledge_docs WHERE id = ?",
            (doc_id,),
        )

    if result.rowcount == 0:
        raise HTTPException(
            status_code=404,
            detail="Artigo não encontrado.",
        )

    write_audit(
        admin["id"],
        "knowledge_deleted",
        detail=doc_id,
    )

    return {"ok": True}
