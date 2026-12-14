"""Rotas de usuários, perfis e filas (painel do administrador)."""

from __future__ import annotations

from collections import defaultdict
import re
import sqlite3
import uuid

from fastapi import APIRouter, Depends, HTTPException

from jdrel.config import ALLOWED_EMAIL_DOMAIN, utc_now
from jdrel.database import db, write_audit
from jdrel.deps import require_admin
from jdrel.schemas import ProfileInput, QueueInput, QueueModulesInput, UserInput, UserUpdateInput
from jdrel.security import hash_password
from jdrel.services.accounts import corporate_email_or_400
from jdrel.services.presence import PRESENCE_TIMEOUT, presence_clear, presence_online
from jdrel.services.modules import clean_module, known_modules

router = APIRouter()


@router.get("/api/admin/users")
def list_users(
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT
                u.id, u.username, u.email, u.full_name, u.role, u.active,
                u.google_sub IS NOT NULL AS google_linked, u.email_verified,
                u.created_at, u.last_seen_at, u.profile_id,
                COALESCE(p.name, CASE u.role WHEN 'admin'
                    THEN 'Administrador' ELSE 'Técnico' END) AS profile_name,
                (SELECT COUNT(*) FROM attendances a WHERE a.user_id = u.id)
                    AS attendance_count
            FROM users u
            LEFT JOIN profiles p ON p.id = u.profile_id
            WHERE u.deleted_at IS NULL
            ORDER BY u.active DESC, u.role, u.username COLLATE NOCASE
            """
        ).fetchall()

        links = conn.execute(
            """
            SELECT uq.user_id, q.id, q.name
            FROM user_queues uq
            JOIN queues q ON q.id = uq.queue_id
            ORDER BY q.name COLLATE NOCASE
            """
        ).fetchall()

    queues_by_user: dict[str, list[dict[str, str]]] = defaultdict(list)

    for link in links:
        queues_by_user[link["user_id"]].append(
            {"id": link["id"], "name": link["name"]}
        )

    items = []

    for row in rows:
        item = dict(row)
        item["active"] = bool(item["active"])
        item["email"] = item["email"] or ""
        item["google_linked"] = bool(item["google_linked"])
        item["email_verified"] = bool(item["email_verified"])
        item["online"] = item["active"] and presence_online(row["id"])
        item["queues"] = queues_by_user.get(row["id"], [])
        item["is_me"] = row["id"] == admin["id"]
        items.append(item)

    return {
        "items": items,
        "online_count": sum(1 for item in items if item["online"]),
        "presence_timeout": PRESENCE_TIMEOUT,
    }


def _valid_queue_ids(conn: sqlite3.Connection, queue_ids: list[str]) -> list[str]:
    unique = list(dict.fromkeys(queue_ids))

    if not unique:
        return []

    marks = ",".join("?" for _ in unique)
    found = {
        row["id"]
        for row in conn.execute(
            f"SELECT id FROM queues WHERE id IN ({marks})",
            unique,
        )
    }

    missing = [queue_id for queue_id in unique if queue_id not in found]

    if missing:
        raise HTTPException(
            status_code=400,
            detail="Uma das filas escolhidas não existe mais. Atualize a página.",
        )

    return unique


def _set_user_queues(
    conn: sqlite3.Connection,
    user_id: str,
    queue_ids: list[str],
) -> None:
    conn.execute("DELETE FROM user_queues WHERE user_id = ?", (user_id,))
    conn.executemany(
        "INSERT INTO user_queues(user_id, queue_id) VALUES (?, ?)",
        [(user_id, queue_id) for queue_id in queue_ids],
    )


def _resolve_profile(
    conn: sqlite3.Connection,
    profile_id: str | None,
    role: str | None,
) -> sqlite3.Row | None:
    """Perfil escolhido; sem profile_id, usa o perfil padrão do nível (role)."""
    key = profile_id or role

    if not key:
        return None

    profile = conn.execute(
        "SELECT id, name, access FROM profiles WHERE id = ?",
        (key,),
    ).fetchone()

    if not profile:
        raise HTTPException(
            status_code=400,
            detail="O perfil escolhido não existe mais. Atualize a página.",
        )

    return profile


def _ensure_admin_remains(
    conn: sqlite3.Connection,
    exclude_ids: list[str],
) -> None:
    """Garante que sobra pelo menos um administrador ativo."""
    marks = ",".join("?" for _ in exclude_ids) or "''"
    others = conn.execute(
        f"""
        SELECT COUNT(*) FROM users
        WHERE role = 'admin' AND active = 1 AND id NOT IN ({marks})
        """,
        exclude_ids,
    ).fetchone()[0]

    if not others:
        raise HTTPException(
            status_code=400,
            detail="É preciso manter pelo menos um administrador ativo.",
        )


@router.post("/api/admin/users/create")
def create_user_json(
    payload: UserInput,
    admin: dict[str, str] = Depends(require_admin),
):
    email = corporate_email_or_400(payload.email) if payload.email.strip() else None
    # Sem usuário informado, o login é o próprio e-mail.
    username = payload.username.strip() or (email or "")

    if not username or not re.fullmatch(r"[\w.@+-]{2,254}", username):
        raise HTTPException(
            status_code=400,
            detail=(
                "Usuário inválido: use de 2 a 80 letras, números, "
                "ponto, hífen, sublinhado ou @, sem espaços."
            ),
        )

    user_id = str(uuid.uuid4())

    try:
        with db() as conn:
            queue_ids = _valid_queue_ids(conn, payload.queue_ids)
            profile = _resolve_profile(conn, payload.profile_id, payload.role)

            # Técnicos entram somente pelo e-mail corporativo.
            if profile["access"] != "admin" and not email:
                raise HTTPException(
                    status_code=400,
                    detail=f"Informe o e-mail corporativo (@{ALLOWED_EMAIL_DOMAIN}): é com ele que o técnico entra.",
                )

            conn.execute(
                """
                INSERT INTO users(
                    id, username, email, full_name, password_hash, role,
                    profile_id, created_at
                )
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    user_id,
                    username,
                    email,
                    payload.full_name.strip(),
                    hash_password(payload.password),
                    profile["access"],
                    profile["id"],
                    utc_now(),
                ),
            )

            _set_user_queues(conn, user_id, queue_ids)

    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe um usuário com este login ou e-mail.",
        )

    write_audit(
        admin["id"],
        "user_created",
        detail=f"{username}:{profile['name']}",
    )

    return {
        "ok": True,
        "id": user_id,
        "username": username,
        "email": email or "",
        "role": profile["access"],
        "profile_name": profile["name"],
    }


@router.patch("/api/admin/users/{user_id}")
def update_user(
    user_id: str,
    payload: UserUpdateInput,
    admin: dict[str, str] = Depends(require_admin),
):
    changes: list[str] = []

    with db() as conn:
        target = conn.execute(
            "SELECT id, username, email, role, active, profile_id FROM users WHERE id = ? AND deleted_at IS NULL",
            (user_id,),
        ).fetchone()

        if not target:
            raise HTTPException(
                status_code=404,
                detail="Usuário não encontrado.",
            )

        profile = None

        if payload.profile_id is not None or payload.role is not None:
            profile = _resolve_profile(conn, payload.profile_id, payload.role)

        new_role = profile["access"] if profile else target["role"]
        new_active = (
            bool(target["active"]) if payload.active is None else payload.active
        )

        if user_id == admin["id"] and (new_role != "admin" or not new_active):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Você não pode remover o próprio acesso de administrador "
                    "nem desativar a própria conta."
                ),
            )

        if target["role"] == "admin" and target["active"] and (
            new_role != "admin" or not new_active
        ):
            _ensure_admin_remains(conn, [user_id])

        if payload.email is not None:
            new_email = (
                corporate_email_or_400(payload.email)
                if payload.email.strip()
                else None
            )

            if not new_email and new_role != "admin":
                raise HTTPException(
                    status_code=400,
                    detail="Técnicos precisam de um e-mail corporativo para entrar.",
                )

            if new_email != (target["email"] or None):
                try:
                    # E-mail novo: desfaz o vínculo com a conta Google anterior.
                    conn.execute(
                        "UPDATE users SET email = ?, google_sub = NULL WHERE id = ?",
                        (new_email, user_id),
                    )
                except sqlite3.IntegrityError:
                    raise HTTPException(
                        status_code=409,
                        detail="Este e-mail já está em uso por outro usuário.",
                    )
                changes.append("e-mail")
        elif target["role"] == "admin" and new_role != "admin" and not target["email"]:
            raise HTTPException(
                status_code=400,
                detail="Para virar técnico, informe o e-mail corporativo: é com ele que o técnico entra.",
            )

        if payload.full_name is not None:
            conn.execute(
                "UPDATE users SET full_name = ? WHERE id = ?",
                (payload.full_name.strip(), user_id),
            )
            changes.append("nome")

        if profile and profile["id"] != target["profile_id"]:
            conn.execute(
                "UPDATE users SET role = ?, profile_id = ? WHERE id = ?",
                (profile["access"], profile["id"], user_id),
            )
            changes.append(f"perfil={profile['name']}")

        if payload.active is not None and payload.active != bool(target["active"]):
            conn.execute(
                "UPDATE users SET active = ? WHERE id = ?",
                (1 if payload.active else 0, user_id),
            )
            changes.append("ativado" if payload.active else "desativado")

        if payload.queue_ids is not None:
            _set_user_queues(
                conn,
                user_id,
                _valid_queue_ids(conn, payload.queue_ids),
            )
            changes.append("filas")

        if payload.password:
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(payload.password), user_id),
            )
            changes.append("senha")

        # Conta desativada ou senha trocada: encerra as sessões abertas.
        if payload.password or (
            payload.active is False and target["active"]
        ):
            conn.execute(
                "DELETE FROM web_sessions WHERE user_id = ?",
                (user_id,),
            )

    if payload.password or payload.active is False:
        presence_clear(user_id)

    if changes:
        write_audit(
            admin["id"],
            "user_updated",
            detail=f"{target['username']}:{','.join(changes)}",
        )

    return {"ok": True, "changes": changes}


@router.delete("/api/admin/users/{user_id}")
def delete_user(
    user_id: str,
    admin: dict[str, str] = Depends(require_admin),
):
    """Exclui o usuário: ele some da lista e não entra mais. Os atendimentos
    dele continuam no histórico, com o nome que ele tinha. O e-mail e o
    usuário ficam livres para um novo cadastro."""
    if user_id == admin["id"]:
        raise HTTPException(
            status_code=400,
            detail="Você não pode excluir a própria conta.",
        )

    with db() as conn:
        target = conn.execute(
            "SELECT id, username, email, full_name, role, active FROM users "
            "WHERE id = ? AND deleted_at IS NULL",
            (user_id,),
        ).fetchone()

        if not target:
            raise HTTPException(status_code=404, detail="Usuário não encontrado.")

        if target["role"] == "admin" and target["active"]:
            _ensure_admin_remains(conn, [user_id])

        attendance_count = conn.execute(
            "SELECT COUNT(*) FROM attendances WHERE user_id = ?",
            (user_id,),
        ).fetchone()[0]

        conn.execute(
            """
            UPDATE users
            SET deleted_at = ?, active = 0, email = NULL, google_sub = NULL,
                username = ?, password_hash = ?,
                full_name = CASE WHEN full_name = '' THEN ? ELSE full_name END
            WHERE id = ?
            """,
            (
                utc_now(),
                # Libera o login antigo para um novo cadastro.
                f"excluido-{user_id}",
                hash_password(uuid.uuid4().hex),
                target["email"] or target["username"],
                user_id,
            ),
        )
        conn.execute("DELETE FROM web_sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM user_queues WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM password_resets WHERE user_id = ?", (user_id,))

    presence_clear(user_id)
    write_audit(
        admin["id"],
        "user_deleted",
        detail=f"{target['email'] or target['username']}; atendimentos mantidos: {attendance_count}",
    )

    return {"ok": True, "attendances_kept": attendance_count}


# Cada perfil tem um nome livre (ex.: Supervisor, Estagiário) e um nível de
# acesso: "admin" vê o Painel do Administrador, "tecnico" não.
@router.get("/api/admin/profiles")
def list_profiles(
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.name, p.access, p.builtin, p.created_at,
                   (SELECT COUNT(*) FROM users u
                    WHERE u.profile_id = p.id AND u.deleted_at IS NULL) AS member_count
            FROM profiles p
            ORDER BY p.builtin DESC, p.access DESC, p.name COLLATE NOCASE
            """
        ).fetchall()

    return {
        "items": [
            {**dict(row), "builtin": bool(row["builtin"])}
            for row in rows
        ]
    }


def _clean_profile_name(name: str) -> str:
    name = " ".join(name.split())

    if len(name) < 2:
        raise HTTPException(
            status_code=400,
            detail="Informe um nome de perfil com pelo menos 2 caracteres.",
        )

    return name


@router.post("/api/admin/profiles")
def create_profile(
    payload: ProfileInput,
    admin: dict[str, str] = Depends(require_admin),
):
    name = _clean_profile_name(payload.name)
    profile_id = str(uuid.uuid4())

    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO profiles(id, name, access, builtin, created_at) "
                "VALUES (?, ?, ?, 0, ?)",
                (profile_id, name, payload.access, utc_now()),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe um perfil com esse nome.",
        )

    write_audit(admin["id"], "profile_created", detail=f"{name}:{payload.access}")

    return {"ok": True, "id": profile_id, "name": name, "access": payload.access}


@router.put("/api/admin/profiles/{profile_id}")
def update_profile(
    profile_id: str,
    payload: ProfileInput,
    admin: dict[str, str] = Depends(require_admin),
):
    name = _clean_profile_name(payload.name)

    try:
        with db() as conn:
            profile = conn.execute(
                "SELECT id, access, builtin FROM profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()

            if not profile:
                raise HTTPException(status_code=404, detail="Perfil não encontrado.")

            if profile["builtin"] and payload.access != profile["access"]:
                raise HTTPException(
                    status_code=400,
                    detail="O nível de acesso dos perfis padrão não pode ser alterado.",
                )

            if profile["access"] == "admin" and payload.access != "admin":
                members = [
                    row["id"]
                    for row in conn.execute(
                        "SELECT id FROM users WHERE profile_id = ?",
                        (profile_id,),
                    )
                ]

                if admin["id"] in members:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Você está neste perfil: tirar o acesso de "
                            "administrador dele removeria o seu próprio acesso."
                        ),
                    )

                if members:
                    _ensure_admin_remains(conn, members)

            conn.execute(
                "UPDATE profiles SET name = ?, access = ? WHERE id = ?",
                (name, payload.access, profile_id),
            )
            # O nível de acesso de quem usa o perfil acompanha a mudança.
            conn.execute(
                "UPDATE users SET role = ? WHERE profile_id = ?",
                (payload.access, profile_id),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe um perfil com esse nome.",
        )

    write_audit(admin["id"], "profile_updated", detail=f"{name}:{payload.access}")

    return {"ok": True, "id": profile_id, "name": name, "access": payload.access}


@router.delete("/api/admin/profiles/{profile_id}")
def delete_profile(
    profile_id: str,
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        profile = conn.execute(
            "SELECT name, access, builtin FROM profiles WHERE id = ?",
            (profile_id,),
        ).fetchone()

        if not profile:
            raise HTTPException(status_code=404, detail="Perfil não encontrado.")

        if profile["builtin"]:
            raise HTTPException(
                status_code=400,
                detail="Os perfis padrão (Técnico e Administrador) não podem ser excluídos.",
            )

        # Quem usava o perfil volta para o perfil padrão do mesmo nível de acesso.
        moved = conn.execute(
            "UPDATE users SET profile_id = ? WHERE profile_id = ?",
            (profile["access"], profile_id),
        ).rowcount

        conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))

    write_audit(admin["id"], "profile_deleted", detail=profile["name"])

    return {"ok": True, "moved": moved}


@router.get("/api/admin/queues")
def list_queues(
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        rows = conn.execute(
            """
            SELECT q.id, q.name, q.created_at,
                   (SELECT COUNT(*) FROM user_queues uq
                    WHERE uq.queue_id = q.id) AS member_count
            FROM queues q
            ORDER BY q.name COLLATE NOCASE
            """
        ).fetchall()
        modules: dict[str, list[str]] = {}
        for link in conn.execute("SELECT queue_id, module FROM queue_modules ORDER BY module COLLATE NOCASE"):
            modules.setdefault(link["queue_id"], []).append(link["module"])
        known = known_modules(conn)

    return {
        "items": [{**dict(row), "modules": modules.get(row["id"], [])} for row in rows],
        "modules": known,
    }


@router.put("/api/admin/queues/{queue_id}/modules")
def set_queue_modules(
    queue_id: str,
    payload: QueueModulesInput,
    admin: dict[str, str] = Depends(require_admin),
):
    """Módulos desta fila: na Base de Procedimentos, os atendimentos desses
    módulos ficam nela. Um módulo fica em uma fila só."""
    names: dict[str, str] = {}
    for module in payload.modules:
        module = clean_module(module)
        if module:
            names.setdefault(module.casefold(), module)

    with db() as conn:
        queue = conn.execute("SELECT name FROM queues WHERE id = ?", (queue_id,)).fetchone()
        if not queue:
            raise HTTPException(status_code=404, detail="Fila não encontrada.")

        taken = [
            f"{row['module']} (fila {row['name']})"
            for row in conn.execute(
                """
                SELECT qm.module, q.name FROM queue_modules qm JOIN queues q ON q.id = qm.queue_id
                WHERE qm.queue_id <> ?
                """,
                (queue_id,),
            )
            if row["module"].casefold() in names
        ]
        if taken:
            raise HTTPException(
                status_code=409,
                detail="Estes módulos já estão em outra fila: " + ", ".join(taken) + ". Tire de lá primeiro.",
            )

        conn.execute("DELETE FROM queue_modules WHERE queue_id = ?", (queue_id,))
        conn.executemany(
            "INSERT INTO queue_modules(queue_id, module) VALUES (?, ?)",
            [(queue_id, module) for module in names.values()],
        )

    write_audit(admin["id"], "queue_modules", detail=f"{queue['name']}: {', '.join(names.values()) or '(nenhum)'}")
    return {"ok": True, "modules": sorted(names.values(), key=str.casefold)}


@router.post("/api/admin/queues")
def create_queue(
    payload: QueueInput,
    admin: dict[str, str] = Depends(require_admin),
):
    name = " ".join(payload.name.split())

    if len(name) < 2:
        raise HTTPException(
            status_code=400,
            detail="Informe um nome de fila com pelo menos 2 caracteres.",
        )

    queue_id = str(uuid.uuid4())

    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO queues(id, name, created_at) VALUES (?, ?, ?)",
                (queue_id, name, utc_now()),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe uma fila com esse nome.",
        )

    write_audit(admin["id"], "queue_created", detail=name)

    return {"ok": True, "id": queue_id, "name": name}


@router.put("/api/admin/queues/{queue_id}")
def rename_queue(
    queue_id: str,
    payload: QueueInput,
    admin: dict[str, str] = Depends(require_admin),
):
    name = " ".join(payload.name.split())

    if len(name) < 2:
        raise HTTPException(
            status_code=400,
            detail="Informe um nome de fila com pelo menos 2 caracteres.",
        )

    try:
        with db() as conn:
            updated = conn.execute(
                "UPDATE queues SET name = ? WHERE id = ?",
                (name, queue_id),
            ).rowcount
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409,
            detail="Já existe uma fila com esse nome.",
        )

    if not updated:
        raise HTTPException(status_code=404, detail="Fila não encontrada.")

    write_audit(admin["id"], "queue_renamed", detail=name)

    return {"ok": True, "id": queue_id, "name": name}


@router.delete("/api/admin/queues/{queue_id}")
def delete_queue(
    queue_id: str,
    admin: dict[str, str] = Depends(require_admin),
):
    with db() as conn:
        row = conn.execute(
            "SELECT name FROM queues WHERE id = ?",
            (queue_id,),
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Fila não encontrada.")

        conn.execute("DELETE FROM queues WHERE id = ?", (queue_id,))

    write_audit(admin["id"], "queue_deleted", detail=row["name"])

    return {"ok": True}
