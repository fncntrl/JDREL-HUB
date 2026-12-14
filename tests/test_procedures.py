"""Base de Procedimentos: histórico de toda a equipe.

Atendimento encerrado aparece para todos (só o registro SGD); gravações e
transcrição continuam do dono e do administrador; excluir é só do admin."""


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
    assert mine["mine"] and mine["can_open"] and mine["status"] != "finalizado"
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
    assert 'id="procTable"' in knowledge_view and 'id="kbModules"' not in knowledge_view
    admin_pane = html.split('data-admin-pane="knowledge"', 1)[1]
    assert 'id="kbModules"' in admin_pane
