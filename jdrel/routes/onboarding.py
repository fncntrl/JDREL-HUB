"""Boas-vindas do primeiro acesso: o colaborador novo vê como usar o site e
informa de quais filas faz parte. Escolher as próprias filas só vale nesse
primeiro acesso; depois, quem muda é o administrador."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from jdrel.config import utc_now
from jdrel.database import db, write_audit
from jdrel.deps import get_current_user
from jdrel.routes.admin_users import _set_user_queues, _valid_queue_ids
from jdrel.schemas import OnboardingInput

router = APIRouter()


def _queues(user_id: str) -> tuple[list[dict[str, str]], list[str]]:
    with db() as conn:
        queues = [
            {"id": row["id"], "name": row["name"]}
            for row in conn.execute("SELECT id, name FROM queues ORDER BY name COLLATE NOCASE")
        ]
        selected = [
            row["queue_id"]
            for row in conn.execute("SELECT queue_id FROM user_queues WHERE user_id = ?", (user_id,))
        ]
    return queues, selected


@router.get("/api/onboarding")
def get_onboarding(user: dict = Depends(get_current_user)):
    queues, selected = _queues(user["id"])
    return {"needs_onboarding": user["needs_onboarding"], "queues": queues, "selected": selected}


@router.post("/api/onboarding")
def finish_onboarding(payload: OnboardingInput, user: dict = Depends(get_current_user)):
    if not user["needs_onboarding"]:
        raise HTTPException(
            status_code=409,
            detail="As boas-vindas já foram concluídas. Para mudar de fila, fale com um administrador.",
        )

    with db() as conn:
        has_queues = conn.execute("SELECT 1 FROM queues LIMIT 1").fetchone() is not None
        queue_ids = _valid_queue_ids(conn, payload.queue_ids)

        if has_queues and not queue_ids:
            raise HTTPException(status_code=400, detail="Escolha pelo menos uma fila.")

        # Só conclui uma vez (duas abas ao mesmo tempo não gravam duas vezes).
        done = conn.execute(
            "UPDATE users SET onboarded_at = ? WHERE id = ? AND onboarded_at IS NULL",
            (utc_now(), user["id"]),
        ).rowcount
        if not done:
            raise HTTPException(status_code=409, detail="As boas-vindas já foram concluídas.")

        _set_user_queues(conn, user["id"], queue_ids)
        names = [
            row["name"]
            for row in conn.execute(
                f"SELECT name FROM queues WHERE id IN ({','.join('?' for _ in queue_ids)})", queue_ids
            )
        ] if queue_ids else []

    write_audit(user["id"], "onboarding_done", detail=", ".join(names) or "sem fila")
    return {"ok": True, "queues": names}
