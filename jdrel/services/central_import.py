"""Importação de módulos inteiros da Central (tarefa em segundo plano)."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Any

from fastapi.concurrency import run_in_threadpool

from jdrel.config import log, utc_now
from jdrel.database import db, write_audit
from jdrel.services.central import CENTRAL_MODULES, central_request, search_central, upsert_central_docs

# ------------------------------------------------------------
# Importação de módulos inteiros da Central (somente admin)
# ------------------------------------------------------------
CENTRAL_IMPORT_PAGE_SIZE = 100

CENTRAL_IMPORT_PAUSE = 1.5

_module_import_task: asyncio.Task | None = None

_module_import_current: int | None = None


def _import_status_update(module_id: int, **fields: Any) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT INTO central_module_imports(module_id, name)
            VALUES(?, ?)
            ON CONFLICT(module_id) DO NOTHING
            """,
            (module_id, CENTRAL_MODULES.get(module_id, f"Módulo {module_id}")),
        )

        if fields:
            assignments = ", ".join(f"{key} = ?" for key in fields)
            conn.execute(
                f"UPDATE central_module_imports SET {assignments} WHERE module_id = ?",
                [*fields.values(), module_id],
            )


async def _fetch_module_page(module_id: int, page: int) -> tuple[list[dict[str, Any]], int]:
    params = {
        "palavraChave": "",
        "numeroPagina": str(page),
        "linhasPorPagina": CENTRAL_IMPORT_PAGE_SIZE,
        "modulosSolucoes": str(module_id),
        "topicosTelefonia": "",
        "idTelaContabil": "",
        "isBuscarModuloGeral": False,
        "codigoSolucoesVinculadaMensagemErro": "",
        "areaTecnica": "false",
        "origem": "0",
        "visivelEm": "1,2",
    }
    last_error: Exception | None = None

    for attempt in range(3):
        try:
            return await central_request(params, timeout=40)
        except RuntimeError as exc:
            last_error = exc
            await asyncio.sleep(3 * (attempt + 1))

    raise RuntimeError(str(last_error))


async def run_module_import(module_id: int, user_id: str) -> None:
    global _module_import_current
    _module_import_current = module_id
    name = CENTRAL_MODULES.get(module_id, f"Módulo {module_id}")
    imported = 0

    try:
        await run_in_threadpool(
            _import_status_update,
            module_id,
            status="running",
            error="",
            imported=0,
            started_at=utc_now(),
            finished_at=None,
        )
        page = 1
        total = 0
        seen = 0

        while True:
            articles, total = await _fetch_module_page(module_id, page)

            if page == 1:
                await run_in_threadpool(_import_status_update, module_id, total=total)

            if not articles and seen >= total:
                break

            # Garante o módulo mesmo se a Central não o informar no artigo.
            for article in articles:
                article["module_id"] = article.get("module_id") or module_id
                article["module"] = article.get("module") or name

            imported += await run_in_threadpool(upsert_central_docs, articles)
            seen += CENTRAL_IMPORT_PAGE_SIZE
            await run_in_threadpool(_import_status_update, module_id, imported=imported)

            if seen >= total or page >= 200:
                break

            page += 1
            await asyncio.sleep(CENTRAL_IMPORT_PAUSE)

        try:
            fixed = await classify_unknown_docs()

            if fixed:
                log.info("Central: %s artigos antigos classificados por módulo", fixed)
        except Exception as exc:  # noqa: BLE001
            log.warning("Central: falha ao classificar artigos antigos: %s", exc)

        await run_in_threadpool(
            _import_status_update,
            module_id,
            status="done",
            imported=imported,
            finished_at=utc_now(),
        )
        await run_in_threadpool(
            write_audit,
            user_id,
            "central_module_imported",
            None,
            f"{name} ({module_id}): {imported} de {total} artigos",
        )
        log.info("Central: módulo %s importado (%s/%s)", name, imported, total)
    except Exception as exc:  # noqa: BLE001 — registra qualquer falha no painel
        log.warning("Central: falha ao importar módulo %s: %s", name, exc)
        await run_in_threadpool(
            _import_status_update,
            module_id,
            status="error",
            error=str(exc)[:300],
            imported=imported,
            finished_at=utc_now(),
        )
    finally:
        _module_import_current = None


async def classify_unknown_docs(limit: int = 40) -> int:
    """Descobre o módulo dos artigos da Central gravados sem módulo,
    pesquisando o título de cada um."""
    def pending() -> list[sqlite3.Row]:
        with db() as conn:
            return conn.execute(
                """
                SELECT id, title, code FROM knowledge_docs
                WHERE module_id IS NULL AND code IS NOT NULL
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

    def save(doc_id: str, module_id: int, module: str) -> None:
        with db() as conn:
            conn.execute(
                "UPDATE knowledge_docs SET module_id = ?, module = ? WHERE id = ?",
                (module_id, module, doc_id),
            )

    fixed = 0

    for row in await run_in_threadpool(pending):
        try:
            results = await search_central(row["title"][:150], rows=10)
        except RuntimeError:
            break

        match = next(
            (a for a in results if a["code"] == row["code"] and a.get("module_id")),
            None,
        )

        if match:
            await run_in_threadpool(save, row["id"], match["module_id"], match["module"])
            fixed += 1

        await asyncio.sleep(0.5)

    return fixed


def import_running() -> bool:
    return _module_import_task is not None and not _module_import_task.done()


def current_import() -> int | None:
    """Módulo sendo importado agora (None se nenhum)."""
    return _module_import_current if import_running() else None


def start_import(module_id: int, user_id: str) -> None:
    global _module_import_task

    _module_import_task = asyncio.create_task(run_module_import(module_id, user_id))
