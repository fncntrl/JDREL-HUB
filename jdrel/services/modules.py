"""Módulos do registro SGD (Utilitários, Folha, Portal do Cliente...) e em
qual fila de atendimento cada um fica na Base de Procedimentos."""

from __future__ import annotations

import sqlite3

from jdrel.database import db, fold
from jdrel.services.central import CENTRAL_MODULES

# Nomes padrão: os módulos da Central de Soluções e alguns usados no suporte.
STANDARD_MODULES = sorted(
    set(CENTRAL_MODULES.values()) | {"Backup em Nuvem", "Geral"},
    key=str.casefold,
)


def clean_module(name: str) -> str:
    return " ".join((name or "").split())[:60]


def known_modules(conn: sqlite3.Connection) -> list[str]:
    """Padrão + os ligados a filas + os já usados em atendimentos (sem repetir)."""
    names = list(STANDARD_MODULES)
    names += [row[0] for row in conn.execute("SELECT module FROM queue_modules")]
    names += [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT TRIM(sgd_module) FROM attendances WHERE TRIM(COALESCE(sgd_module, '')) <> ''"
        )
    ]
    seen: dict[str, str] = {}
    for name in names:
        name = clean_module(name)
        if name and name.casefold() not in seen:
            seen[name.casefold()] = name
    return sorted(seen.values(), key=str.casefold)


def prompt_modules(conn: sqlite3.Connection) -> list[str]:
    """Lista que a IA usa para escolher o módulo: padrão + os ligados a filas."""
    names = list(STANDARD_MODULES) + [row[0] for row in conn.execute("SELECT module FROM queue_modules")]
    seen: dict[str, str] = {}
    for name in names:
        name = clean_module(name)
        if name and name.casefold() not in seen:
            seen[name.casefold()] = name
    return sorted(seen.values(), key=str.casefold)


def module_choices() -> list[str]:
    with db() as conn:
        return prompt_modules(conn)


def canonical_module(conn: sqlite3.Connection, name: str) -> str:
    """Mesma grafia de um módulo conhecido ("UTILITÁRIOS" → "Utilitários")."""
    name = clean_module(name)
    for known in prompt_modules(conn):
        if known.casefold() == name.casefold():
            return known
    return name


def module_queues(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """módulo (fold) → nomes das filas a que ele pertence."""
    mapping: dict[str, list[str]] = {}
    for row in conn.execute(
        """
        SELECT qm.module, q.name FROM queue_modules qm
        JOIN queues q ON q.id = qm.queue_id
        ORDER BY q.name COLLATE NOCASE
        """
    ):
        mapping.setdefault(fold(row["module"]), []).append(row["name"])
    return mapping


# Proposta inicial aprovada (14/12/2026); ajustável em Painel › Filas.
DEFAULT_QUEUE_MODULES = {
    "SUtecnica": ["Utilitários", "Backup em Nuvem", "Área Técnica", "Atualizar", "Geral"],
    "SUtecnicaOnvPort": ["Portal do Cliente"],
    "SUtecDomMess": ["Domínio Messenger"],
    "SUtecDomProc": ["Domínio Processos"],
    "SUfolha": ["Folha", "Portal do Empregado", "Domínio Benefícios"],
    "SUescrita": ["Escrita"],
    "SUcontabil": ["Contabilidade", "Contabilidade Digital", "LALUR", "Patrimônio"],
}
