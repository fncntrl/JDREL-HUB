"""Diagnóstico do banco: mostra qual banco está em uso e lista os usuários.

Uso (na pasta do projeto):  .venv/Scripts/python scripts/diagnostico_usuarios.py
"""

import sys
from pathlib import Path

# Permite rodar de qualquer pasta: a raiz do projeto entra no caminho de import.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jdrel.config import DB_PATH  # noqa: E402
from jdrel.database import db  # noqa: E402

print("\n=== DIAGNÓSTICO DO BANCO JDREL HUB ===")
print(f"Banco utilizado: {DB_PATH}")

with db() as conn:
    users = conn.execute(
        "SELECT id, username, role FROM users"
    ).fetchall()

    print("\nUsuários encontrados:")

    if not users:
        print("Nenhum usuário cadastrado.")

    for user in users:
        print(
            f"ID: {user['id']} | "
            f"Usuário: {user['username']} | "
            f"Perfil: {user['role']}"
        )
