"""Atendimentos: criar, encerrar, listar, abrir, salvar SGD, excluir e permissões."""

import base64

from jdrel.config import STORAGE_DIR

PNG_1PX = "data:image/png;base64," + base64.b64encode(
    bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
    )
).decode()


def test_ciclo_completo(admin, attendance):
    attendance_id = attendance()

    frames = admin.post(f"/api/attendances/{attendance_id}/frames", json={"frames": [{"second": 3, "data_url": PNG_1PX}]})
    assert frames.status_code == 200 and len(frames.json()["saved"]) == 1

    assert admin.post(f"/api/attendances/{attendance_id}/finish", json={}).status_code == 200
    assert admin.put(f"/api/attendances/{attendance_id}/sgd", json={"sgd_text": "1. Reiniciei o agente."}).status_code == 200
    summary = admin.put(
        f"/api/attendances/{attendance_id}/sgd-summary",
        json={"module": "Utilitários", "subject": "Utilitários - Agente parado", "question": "Preciso de ajuda."},
    )
    assert summary.status_code == 200

    data = admin.get(f"/api/attendances/{attendance_id}").json()
    assert data["status"] == "finalizado"
    assert data["sgd_text"] == "1. Reiniciei o agente."
    assert data["sgd_subject"] == "Utilitários - Agente parado"
    assert len(data["transcript"]) == 2
    assert admin.get(f"/api/attendances/{attendance_id}/versions").json()["items"]

    listed = admin.get("/api/attendances").json()
    assert any(item["id"] == attendance_id for item in listed["items"])


def test_quadro_com_segundo_invalido_e_recusado(admin, attendance):
    """'inf' ou negativo no segundo do quadro derrubava a rota com erro 500."""
    attendance_id = attendance()
    for second in ("Infinity", "-5"):
        body = '{"frames": [{"second": %s, "data_url": "%s"}]}' % (second, PNG_1PX)
        response = admin.post(
            f"/api/attendances/{attendance_id}/frames",
            content=body,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422, (second, response.status_code)


def test_trecho_de_audio_com_tempo_invalido_e_recusado(admin, attendance):
    attendance_id = attendance()
    response = admin.post(
        f"/api/attendances/{attendance_id}/transcribe",
        data={"source": "cliente", "offset_seconds": "inf", "chunk_index": "0", "live": "1"},
        files={"audio": ("c.webm", b"\x1aE\xdf\xa3" + b"0" * 100, "audio/webm")},
    )
    assert response.status_code == 422


def test_trecho_de_audio_fica_salvo(admin, attendance):
    attendance_id = attendance()
    response = admin.post(
        f"/api/attendances/{attendance_id}/transcribe",
        data={"source": "tecnico", "offset_seconds": "10", "chunk_index": "1", "live": "1"},
        files={"audio": ("c.webm", b"\x1aE\xdf\xa3" + b"0" * 100, "audio/webm")},
    )
    assert response.status_code == 200 and response.json()["saved"] is True
    assert list((STORAGE_DIR / attendance_id / "audio_tecnico").glob("*.webm"))

    bad = admin.post(
        f"/api/attendances/{attendance_id}/transcribe",
        data={"source": "hacker"},
        files={"audio": ("c.webm", b"123", "audio/webm")},
    )
    assert bad.status_code == 400


def test_gravacao_da_tela_envio_e_download(admin, attendance):
    attendance_id = attendance()
    upload = admin.post(
        f"/api/attendances/{attendance_id}/files/screen_recording",
        files={"file": ("tela.webm", b"\x1aE\xdf\xa3" + b"v" * 2048, "video/webm")},
        data={"duration": "12.5"},
    )
    assert upload.status_code == 200, upload.text
    media = admin.get(f"/api/attendances/{attendance_id}/media/screen_recording")
    assert media.status_code == 200 and len(media.content) == 2052
    assert admin.get(f"/api/attendances/{attendance_id}/media/audio_cliente").status_code == 404
    assert admin.post(f"/api/attendances/{attendance_id}/files/script", files={"file": ("x.js", b"1")}).status_code == 400
    assert media.headers["content-type"] == "video/webm"
    assert media.headers["content-security-policy"] == "sandbox"


def test_gravacao_nao_aceita_html_nem_svg(admin, attendance, make_user):
    """Falha A1: uma "gravação" .html/.svg seria servida como página do site
    (o script rodaria com a sessão de quem abrisse o link, ex.: o admin)."""
    _, tech = make_user()
    attendance_id = attendance(client=tech)
    page = b"<script>fetch('/api/admin/users')</script>"
    for name, content_type in (("x.html", "text/html"), ("x.svg", "image/svg+xml"), ("x.htm", "video/webm"), ("semextensao", "text/html")):
        response = tech.post(
            f"/api/attendances/{attendance_id}/files/screen_recording",
            files={"file": (name, page, content_type)},
        )
        assert response.status_code == 400, name
    assert not list((STORAGE_DIR / attendance_id).glob("screen_recording.*"))

    chunk = tech.post(
        f"/api/attendances/{attendance_id}/transcribe",
        data={"source": "cliente", "offset_seconds": "0", "chunk_index": "0"},
        files={"audio": ("c.html", page, "text/html")},
    )
    assert chunk.status_code == 400

    # Arquivo perigoso gravado antes da correção: nunca é servido.
    (STORAGE_DIR / attendance_id).mkdir(parents=True, exist_ok=True)
    (STORAGE_DIR / attendance_id / "screen_recording.html").write_bytes(page)
    assert admin.get(f"/api/attendances/{attendance_id}/media/screen_recording").status_code == 404

    # Sem extensão no nome, vale o tipo de áudio/vídeo informado.
    ok = tech.post(
        f"/api/attendances/{attendance_id}/files/audio_cliente",
        files={"file": ("blob", b"\x1aE\xdf\xa3" + b"a" * 100, "audio/webm;codecs=opus")},
    )
    assert ok.status_code == 200 and ok.json()["file"] == "audio_cliente.webm"


def test_tecnico_nao_ve_atendimento_de_outro(admin, attendance, make_user):
    _, tech_a = make_user()
    _, tech_b = make_user()
    attendance_id = attendance(client=tech_a)

    assert tech_b.get(f"/api/attendances/{attendance_id}").status_code == 403
    assert tech_b.delete(f"/api/attendances/{attendance_id}").status_code == 403
    assert tech_b.post("/api/attendances/bulk-delete", json={"ids": [attendance_id]}).status_code == 403
    assert all(item["id"] != attendance_id for item in tech_b.get("/api/attendances").json()["items"])
    # O administrador vê e acessa o atendimento de qualquer técnico.
    assert admin.get(f"/api/attendances/{attendance_id}").status_code == 200


def test_excluir_apaga_arquivos(admin, attendance):
    attendance_id = attendance()
    admin.post(f"/api/attendances/{attendance_id}/frames", json={"frames": [{"second": 1, "data_url": PNG_1PX}]})
    assert (STORAGE_DIR / attendance_id).is_dir()

    assert admin.delete(f"/api/attendances/{attendance_id}").status_code == 200
    assert not (STORAGE_DIR / attendance_id).exists()
    assert admin.get(f"/api/attendances/{attendance_id}").status_code == 404
    assert admin.delete(f"/api/attendances/{attendance_id}").status_code == 404


def test_excluir_em_lote(admin, attendance, tech):
    _, tech_client = tech
    keep = attendance()
    mine = [attendance(client=tech_client) for _ in range(3)]

    # Excluir é só do administrador, nem os próprios o técnico apaga.
    assert tech_client.post("/api/attendances/bulk-delete", json={"ids": mine}).status_code == 403
    assert tech_client.delete(f"/api/attendances/{mine[1]}").status_code == 403

    # O administrador apaga os selecionados, menos o que está sendo gravado.
    response = admin.post("/api/attendances/bulk-delete", json={"ids": mine, "exclude_ids": [mine[0]]})
    assert response.json()["deleted"] == 2
    assert tech_client.get(f"/api/attendances/{mine[0]}").status_code == 200
    assert admin.get(f"/api/attendances/{keep}").status_code == 200

    assert admin.post("/api/attendances/bulk-delete", json={"ids": []}).status_code == 400
