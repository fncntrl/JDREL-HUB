"""Base de Procedimentos: histórico de toda a equipe.

Atendimento encerrado aparece para todos, com o registro SGD e a gravação da
tela; áudios e transcrição continuam do dono e do administrador; excluir é só
do admin."""

import base64

PNG_1PX = "data:image/png;base64," + base64.b64encode(
    bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
    )
).decode()
WEBM = b"\x1aE\xdf\xa3" + b"v" * 200


def _encerrado(client, attendance, subject="Folha - Recálculo de férias", text="1. Recalculei as férias."):
    attendance_id = attendance(client=client)
    assert client.post(f"/api/attendances/{attendance_id}/finish", json={}).status_code == 200
    assert client.put(f"/api/attendances/{attendance_id}/sgd", json={"sgd_text": text}).status_code == 200
    summary = client.put(
        f"/api/attendances/{attendance_id}/sgd-summary",
        json={"module": "Folha", "subject": subject, "question": "Como recalcular as férias?"},
    )
    assert summary.status_code == 200
    return attendance_id


def _ids(client, **params):
    response = client.get("/api/procedures", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_encerrado_aparece_para_toda_a_equipe(attendance, make_user):
    _, tech_a = make_user()
    _, tech_b = make_user()
    attendance_id = _encerrado(tech_a, attendance)

    data = _ids(tech_b)
    item = next(i for i in data["items"] if i["id"] == attendance_id)
    assert item["sgd_subject"] == "Folha - Recálculo de férias" and item["has_sgd"]
    assert item["author"] and not item["mine"] and not item["can_open"]
    assert data["can_delete"] is False

    detail = tech_b.get(f"/api/procedures/{attendance_id}").json()
    assert detail["sgd_text"] == "1. Recalculei as férias."
    assert detail["sgd_question"] == "Como recalcular as férias?"
    # Só o registro: nada de transcrição, gravações, anotações ou análise.
    assert not {"transcript", "media", "notes", "analysis", "articles"} & set(detail)

    # O atendimento completo continua só do dono (e do admin).
    assert tech_b.get(f"/api/attendances/{attendance_id}").status_code == 403
    assert tech_b.get(f"/api/attendances/{attendance_id}/media/audio_cliente").status_code in (403, 404)
    assert tech_b.put(f"/api/attendances/{attendance_id}/sgd", json={"sgd_text": "x"}).status_code == 403


def test_em_andamento_so_para_o_dono_e_o_admin(admin, attendance, make_user):
    _, tech_a = make_user()
    _, tech_b = make_user()
    attendance_id = attendance(client=tech_a)  # não encerrado

    assert all(i["id"] != attendance_id for i in _ids(tech_b)["items"])
    assert tech_b.get(f"/api/procedures/{attendance_id}").status_code == 403

    mine = next(i for i in _ids(tech_a)["items"] if i["id"] == attendance_id)
    assert mine["mine"] and mine["status"] != "finalizado"
    # Abrir o atendimento completo é só do administrador, nem o dono abre.
    assert not mine["can_open"]
    assert tech_a.get(f"/api/attendances/{attendance_id}").status_code == 403
    from_admin = next(i for i in _ids(admin)["items"] if i["id"] == attendance_id)
    assert from_admin["can_open"]


def test_so_o_admin_exclui(admin, attendance, make_user):
    _, tech = make_user()
    attendance_id = _encerrado(tech, attendance)

    assert tech.delete(f"/api/attendances/{attendance_id}").status_code == 403
    assert tech.post("/api/attendances/bulk-delete", json={"ids": [attendance_id]}).status_code == 403
    assert tech.post("/api/attendances/bulk-delete", json={"all": True}).status_code == 403

    assert _ids(admin)["can_delete"] is True
    assert admin.delete(f"/api/attendances/{attendance_id}").status_code == 200
    assert all(i["id"] != attendance_id for i in _ids(tech)["items"])


def test_pesquisa(attendance, make_user):
    _, tech_a = make_user()
    _, tech_b = make_user()
    found = _encerrado(tech_a, attendance, subject="Fiscal - Apuração do ICMS", text="1. Refiz a apuração do ICMS.")
    other = _encerrado(tech_a, attendance, subject="Folha - Rescisão", text="1. Gerei a rescisão (lote zzaqq).")

    ids = [i["id"] for i in _ids(tech_b, q="icms")["items"]]
    assert found in ids and other not in ids
    # Curingas do LIKE são texto comum, não "qualquer coisa".
    assert _ids(tech_b, q="%")["total"] == 0
    assert _ids(tech_b, q="zzaqq")["total"] >= 1
    assert _ids(tech_b, q="zz_qq")["total"] == 0  # sem escape, "_" casaria com o "a"


def test_contador_no_status(attendance, make_user):
    _, tech_a = make_user()
    _, tech_b = make_user()
    before = tech_b.get("/api/status").json()["procedures_count"]
    _encerrado(tech_a, attendance)
    assert tech_b.get("/api/status").json()["procedures_count"] == before + 1


def test_tela_sem_historico_e_artigos_so_no_admin():
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
    assert 'data-view="history"' not in html and 'id="historyView"' not in html
    knowledge_view = html.split('id="knowledgeView"', 1)[1].split("</section>", 1)[0]
    assert 'id="procGrid"' in knowledge_view and 'id="kbModules"' not in knowledge_view
    admin_pane = html.split('data-admin-pane="knowledge"', 1)[1]
    assert 'id="kbModules"' in admin_pane


def test_gravacao_da_tela_para_a_equipe(admin, attendance, make_user):
    _, tech_a = make_user()
    _, tech_b = make_user()
    attendance_id = attendance(client=tech_a)
    up = tech_a.post(
        f"/api/attendances/{attendance_id}/files/screen_recording",
        files={"file": ("tela.webm", WEBM, "video/webm")},
        data={"duration": "12"},
    )
    assert up.status_code == 200, up.text
    assert tech_a.post(f"/api/attendances/{attendance_id}/frames", json={"frames": [{"second": 1, "data_url": PNG_1PX}]}).status_code == 200
    tech_a.post(
        f"/api/attendances/{attendance_id}/files/audio_cliente",
        files={"file": ("a.webm", WEBM, "audio/webm")},
    )

    # Em andamento: colega ainda não vê nada.
    assert tech_b.get(f"/api/procedures/{attendance_id}/screen").status_code == 403
    assert tech_b.get(f"/api/procedures/{attendance_id}/thumb").status_code == 403

    assert tech_a.post(f"/api/attendances/{attendance_id}/finish", json={}).status_code == 200

    item = next(i for i in _ids(tech_b)["items"] if i["id"] == attendance_id)
    assert item["has_screen"] and item["has_thumb"]
    detail = tech_b.get(f"/api/procedures/{attendance_id}").json()
    assert detail["screen"]["url"] == f"/api/procedures/{attendance_id}/screen"
    assert detail["thumb_url"]

    screen = tech_b.get(f"/api/procedures/{attendance_id}/screen")
    assert screen.status_code == 200 and screen.content == WEBM
    assert screen.headers["content-type"].startswith("video/webm")
    assert screen.headers["content-security-policy"] == "sandbox"
    thumb = tech_b.get(f"/api/procedures/{attendance_id}/thumb")
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/png"

    # O áudio não é da equipe.
    assert tech_b.get(f"/api/attendances/{attendance_id}/media/audio_cliente").status_code == 403
    # Áudio completo: só o administrador (nem quem atendeu).
    assert tech_a.get(f"/api/attendances/{attendance_id}/media/audio_cliente").status_code == 403
    assert admin.get(f"/api/attendances/{attendance_id}/media/audio_cliente").status_code == 200


def test_sem_gravacao_da_tela(attendance, make_user):
    _, tech_a = make_user()
    _, tech_b = make_user()
    attendance_id = _encerrado(tech_a, attendance)
    item = next(i for i in _ids(tech_b)["items"] if i["id"] == attendance_id)
    assert not item["has_screen"] and not item["has_thumb"]
    assert tech_b.get(f"/api/procedures/{attendance_id}").json()["screen"] is None
    assert tech_b.get(f"/api/procedures/{attendance_id}/screen").status_code == 404
    assert tech_b.get(f"/api/procedures/{attendance_id}/thumb").status_code == 404


def _fila(admin):
    import uuid
    response = admin.post("/api/admin/queues", json={"name": f"Fila {uuid.uuid4().hex[:6]}"})
    assert response.status_code == 200, response.text
    return response.json()["id"], response.json()["name"]


def test_agrupado_pela_fila_de_quem_atendeu(admin, attendance, make_user):
    fila_x, nome_x = _fila(admin)
    fila_y, _ = _fila(admin)
    _, tech_x = make_user(queue_ids=[fila_x])
    _, tech_y = make_user(queue_ids=[fila_y])
    _, sem_fila = make_user()
    do_x = _encerrado(tech_x, attendance)
    do_sem = _encerrado(sem_fila, attendance)

    # Lista de uma fila: só os atendimentos de quem é dela.
    ids_x = [i["id"] for i in _ids(tech_y, queue=fila_x)["items"]]
    assert do_x in ids_x and do_sem not in ids_x
    assert do_x not in [i["id"] for i in _ids(tech_y, queue=fila_y)["items"]]
    assert next(i for i in _ids(tech_y, queue=fila_x)["items"] if i["id"] == do_x)["queues"] == [nome_x]
    sem = [i["id"] for i in _ids(tech_y, queue="none")["items"]]
    assert do_sem in sem and do_x not in sem

    # Agrupado: as filas do próprio usuário vêm primeiro.
    data = tech_x.get("/api/procedures/groups").json()
    assert data["groups"][0]["id"] == fila_x and data["groups"][0]["mine"]
    grupo_x = next(g for g in data["groups"] if g["id"] == fila_x)
    assert grupo_x["total"] == 1 and grupo_x["items"][0]["id"] == do_x
    assert any(g["id"] == "none" and do_sem in [i["id"] for i in g["items"]] for g in data["groups"])

    # Pesquisa vale dentro dos grupos.
    vazio = tech_x.get("/api/procedures/groups", params={"q": "zzz-nada-zzz"}).json()
    assert all(g["total"] == 0 for g in vazio["groups"])


def test_avisa_quando_a_ia_ainda_esta_gerando(admin, attendance, make_user):
    """Página recarregada no meio da geração: a tela sabe que a IA ainda
    trabalha e espera, em vez de mostrar "sem registro"."""
    from jdrel.services.ai_jobs import ai_job

    _, tech = make_user()
    _, colega = make_user()
    attendance_id = attendance(client=tech)
    assert tech.post(f"/api/attendances/{attendance_id}/finish", json={}).status_code == 200

    with ai_job(attendance_id):
        assert admin.get(f"/api/attendances/{attendance_id}").json()["ai_running"] is True
        assert colega.get(f"/api/procedures/{attendance_id}").json()["ai_running"] is True
        item = next(i for i in _ids(colega)["items"] if i["id"] == attendance_id)
        assert item["ai_running"] is True

    assert admin.get(f"/api/attendances/{attendance_id}").json()["ai_running"] is False
    assert colega.get(f"/api/procedures/{attendance_id}").json()["ai_running"] is False


def test_tecnico_tem_1_hora_para_mexer_no_atendimento_encerrado(admin, attendance, make_user):
    """Depois de 1 hora do encerramento, o técnico não altera mais o
    atendimento, não chama a IA nele e não lê a transcrição de novo (o
    completo é só do administrador). Dentro da hora, termina o registro."""
    from datetime import datetime, timedelta, timezone
    from jdrel.database import db

    _, tech = make_user()
    attendance_id = _encerrado(tech, attendance)

    # Dentro da 1 hora: ainda ajusta o registro.
    assert tech.put(f"/api/attendances/{attendance_id}/sgd", json={"sgd_text": "1. Ajustado."}).status_code == 200

    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    with db() as conn:
        conn.execute("UPDATE attendances SET ended_at = ? WHERE id = ?", (old, attendance_id))

    blocked = [
        tech.put(f"/api/attendances/{attendance_id}/sgd", json={"sgd_text": "trocado"}),
        tech.put(f"/api/attendances/{attendance_id}/sgd-summary", json={"module": "Folha", "subject": "x", "question": "y"}),
        tech.post(f"/api/attendances/{attendance_id}/analyze", json={"notes": "n", "with_sgd": False}),
        tech.post(f"/api/attendances/{attendance_id}/generate", json={"mode": "normal", "notes": ""}),
        tech.post(f"/api/attendances/{attendance_id}/transcribe-pending"),
        tech.post(f"/api/attendances/{attendance_id}/frames", json={"frames": [{"second": 1, "data_url": PNG_1PX}]}),
        tech.post(f"/api/attendances/{attendance_id}/files/screen_recording", files={"file": ("tela.webm", WEBM, "video/webm")}),
        tech.post(f"/api/attendances/{attendance_id}/live-segments", json={"source": "cliente", "segments": []}),
    ]
    assert [r.status_code for r in blocked] == [403] * len(blocked), [r.text[:80] for r in blocked]
    assert "mais de 1 hora" in blocked[0].json()["detail"]

    # A equipe continua vendo o registro na Base; o encerrar de novo não reabre a hora.
    assert tech.get(f"/api/procedures/{attendance_id}").json()["sgd_text"] == "1. Ajustado."
    assert tech.post(f"/api/attendances/{attendance_id}/finish", json={}).status_code == 200
    assert tech.put(f"/api/attendances/{attendance_id}/sgd", json={"sgd_text": "de novo"}).status_code == 403

    # O administrador continua podendo alterar.
    assert admin.put(f"/api/attendances/{attendance_id}/sgd", json={"sgd_text": "1. Revisado pelo admin."}).status_code == 200
