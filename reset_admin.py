
from app import db, DB_PATH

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
