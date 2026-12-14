"""Módulos das filas e descarte de gravações curtas.

Na Base de Procedimentos o atendimento vai para a fila do módulo dele (ex.:
Utilitários → SUtecnica), e não para todas as filas de quem atendeu. Módulo
sem fila continua indo para as filas de quem atendeu. Gravações de poucos
segundos são descartadas ao encerrar."""

import sqlite3
import uuid

from jdrel.database import _migration_16_queue_modules, db


def _fila(admin, modules=None):
    response = admin.post("/api/admin/queues", json={"name": f"Fila {uuid.uuid4().hex[:6]}"})
    assert response.status_code == 200, response.text
    queue_id = response.json()["id"]
    if modules is not None:
        saved = admin.put(f"/api/admin/queues/{queue_id}/modules", json={"modules": modules})
        assert saved.status_code == 200, saved.text
    return queue_id, response.json()["name"]


def _modulo():
    # Nome único: os testes dividem o mesmo banco.
    return f"Módulo {uuid.uuid4().hex[:6]}"


def _encerrado(client, attendance, module):
    attendance_id = attendance(client=client)
    assert client.post(f"/api/attendances/{attendance_id}/finish", json={}).status_code == 200
    assert client.put(f"/api/attendances/{attendance_id}/sgd", json={"sgd_text": "1. Reiniciei o agente."}).status_code == 200
    summary = client.put(
        f"/api/attendances/{attendance_id}/sgd-summary",
        json={"module": module, "subject": f"{module} - Agente parado", "question": "O agente parou."},
    )
    assert summary.status_code == 200, summary.text
    return attendance_id


def _na_fila(client, queue_id, **params):
    response = client.get("/api/procedures", params={"queue": queue_id, **params})
    assert response.status_code == 200, response.text
    return {item["id"]: item for item in response.json()["items"]}


def test_vai_so_para_a_fila_do_modulo(admin, attendance, make_user):
    modulo = _modulo()
    fila_modulo, nome_modulo = _fila(admin, [modulo])
    outra_fila, _ = _fila(admin, [])
    # Quem atendeu está nas duas filas (o caso do print: Utilitários caía
    # também em SUtecnicaOnvPort).
    _, tech = make_user(queue_ids=[fila_modulo, outra_fila])
    attendance_id = _encerrado(tech, attendance, modulo)

    assert attendance_id in _na_fila(tech, fila_modulo)
    assert attendance_id not in _na_fila(tech, outra_fila)
    assert _na_fila(tech, fila_modulo)[attendance_id]["queues"] == [nome_modulo]

    groups = tech.get("/api/procedures/groups").json()["groups"]
    onde = [g["id"] for g in groups if attendance_id in [i["id"] for i in g["items"]]]
    assert onde == [fila_modulo]


def test_modulo_sem_fila_vai_para_as_filas_de_quem_atendeu(admin, attendance, make_user):
    fila_a, _ = _fila(admin)
    fila_b, _ = _fila(admin)
    _, tech = make_user(queue_ids=[fila_a, fila_b])
    attendance_id = _encerrado(tech, attendance, _modulo())

    assert attendance_id in _na_fila(tech, fila_a)
    assert attendance_id in _na_fila(tech, fila_b)
    assert attendance_id not in _na_fila(tech, "none")


def test_modulo_com_fila_nao_fica_em_sem_fila(admin, attendance, make_user):
    modulo = _modulo()
    fila, _ = _fila(admin, [modulo])
    _, sem_fila = make_user()
    attendance_id = _encerrado(sem_fila, attendance, modulo)

    assert attendance_id in _na_fila(sem_fila, fila)
    assert attendance_id not in _na_fila(sem_fila, "none")


def test_filtro_por_modulo(admin, attendance, make_user):
    modulo, outro = _modulo(), _modulo()
    _, tech = make_user()
    deste = _encerrado(tech, attendance, modulo)
    daquele = _encerrado(tech, attendance, outro)

    # Lista: sem diferenciar maiúsculas.
    items = tech.get("/api/procedures", params={"module": modulo.upper()}).json()["items"]
    assert [i["id"] for i in items] == [deste]

    data = tech.get("/api/procedures/groups", params={"module": modulo}).json()
    found = [i["id"] for g in data["groups"] for i in g["items"]]
    assert deste in found and daquele not in found
    assert data["total"] == 1
    # A lista de módulos do filtro ignora o próprio filtro.
    names = {m["name"]: m["total"] for m in data["modules"]}
    assert names[modulo] == 1 and names[outro] == 1


def test_lista_de_modulos(admin, make_user):
    modulo = _modulo()
    _fila(admin, [modulo])
    _, tech = make_user()
    items = tech.get("/api/modules").json()["items"]
    assert {"Utilitários", "Portal do Cliente", "Geral", modulo} <= set(items)


def test_admin_define_os_modulos_da_fila(admin, make_user):
    modulo = _modulo()
    fila, _ = _fila(admin)
    saved = admin.put(f"/api/admin/queues/{fila}/modules", json={"modules": [f"  {modulo} ", modulo.upper(), ""]})
    assert saved.status_code == 200
    assert saved.json()["modules"] == [modulo]

    listed = admin.get("/api/admin/queues").json()
    assert next(q for q in listed["items"] if q["id"] == fila)["modules"] == [modulo]
    assert modulo in listed["modules"]

    # Um módulo fica em uma fila só.
    outra, _ = _fila(admin)
    taken = admin.put(f"/api/admin/queues/{outra}/modules", json={"modules": [modulo]})
    assert taken.status_code == 409 and modulo in taken.json()["detail"]

    # Esvaziar libera o módulo.
    assert admin.put(f"/api/admin/queues/{fila}/modules", json={"modules": []}).status_code == 200
    assert admin.put(f"/api/admin/queues/{outra}/modules", json={"modules": [modulo]}).status_code == 200

    # Excluir a fila apaga os módulos dela.
    assert admin.delete(f"/api/admin/queues/{outra}").status_code == 200
    with db() as conn:
        assert not conn.execute("SELECT 1 FROM queue_modules WHERE queue_id = ?", (outra,)).fetchone()

    _, tech = make_user()
    assert tech.put(f"/api/admin/queues/{fila}/modules", json={"modules": [modulo]}).status_code == 403
    assert admin.put("/api/admin/queues/nao-existe/modules", json={"modules": []}).status_code == 404


def test_modulo_editado_e_limpo(attendance, make_user):
    _, tech = make_user()
    attendance_id = attendance(client=tech)
    tech.put(f"/api/attendances/{attendance_id}/sgd-summary", json={"module": "  Portal   do Cliente ", "subject": "", "question": ""})
    with db() as conn:
        assert conn.execute("SELECT sgd_module FROM attendances WHERE id = ?", (attendance_id,)).fetchone()[0] == "Portal do Cliente"


def test_modulo_da_ia_usa_a_grafia_conhecida(attendance, make_user):
    from jdrel.services.sgd import save_generated_sgd, sgd_instructions

    user, tech = make_user()
    attendance_id = attendance(client=tech)
    with db() as conn:
        user_row = dict(conn.execute("SELECT * FROM users WHERE email = ?", (user["email"],)).fetchone())
    saved = save_generated_sgd(
        attendance_id,
        user_row,
        {"modulo": "UTILITÁRIOS", "assunto": "Utilitários - Agente", "duvida": "x", "registro": "1. Feito."},
        version_label="teste",
        audit_detail="teste",
    )
    assert saved["modulo"] == "Utilitários"

    # A IA recebe a lista de módulos para escolher.
    rules = sgd_instructions("normal", ["Utilitários", "Portal do Cliente"])
    assert "Utilitários, Portal do Cliente" in rules


def _idade(attendance_id, seconds):
    from datetime import datetime, timedelta, timezone

    started = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with db() as conn:
        conn.execute("UPDATE attendances SET started_at = ? WHERE id = ?", (started, attendance_id))


def test_descarta_gravacao_curta(attendance, make_user):
    _, tech = make_user()
    _, outro = make_user()
    attendance_id = attendance(client=tech)

    assert outro.post(f"/api/attendances/{attendance_id}/discard").status_code == 403
    assert tech.post(f"/api/attendances/{attendance_id}/discard").status_code == 200
    with db() as conn:
        assert not conn.execute("SELECT 1 FROM attendances WHERE id = ?", (attendance_id,)).fetchone()
    assert attendance_id not in [i["id"] for i in tech.get("/api/procedures").json()["items"]]


def test_nao_descarta_longo_nem_encerrado(attendance, make_user):
    _, tech = make_user()
    longo = attendance(client=tech)
    _idade(longo, 120)
    assert tech.post(f"/api/attendances/{longo}/discard").status_code == 409

    encerrado = attendance(client=tech)
    assert tech.post(f"/api/attendances/{encerrado}/finish", json={}).status_code == 200
    assert tech.post(f"/api/attendances/{encerrado}/discard").status_code == 409
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM attendances WHERE id IN (?, ?)", (longo, encerrado)).fetchone()[0] == 2


def test_migracao_ja_vem_com_a_divisao_aprovada():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE queues (id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL COLLATE NOCASE, created_at TEXT NOT NULL)")
    conn.execute("INSERT INTO queues VALUES ('q1', 'SUtecnica', 'x'), ('q2', 'sutecnicaonvport', 'x'), ('q3', 'SUtecnicaOnb', 'x')")
    _migration_16_queue_modules(conn)
    rows = {(q, m) for q, m in conn.execute("SELECT queue_id, module FROM queue_modules")}
    assert ("q1", "Utilitários") in rows and ("q2", "Portal do Cliente") in rows
    assert not [r for r in rows if r[0] == "q3"]
    # Rodar de novo não duplica.
    _migration_16_queue_modules(conn)
    assert len(rows) == conn.execute("SELECT COUNT(*) FROM queue_modules").fetchone()[0]
