"""Arquivos de deploy (Railway/Docker): porta, entrada do container e Volume."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_dockerfile_usa_a_porta_do_railway_e_o_entrypoint():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--port ${PORT:-8000}" in dockerfile
    assert 'ENTRYPOINT ["/app/docker-entrypoint.sh"]' in dockerfile
    # O container começa como root (para a pasta do Volume) e o script troca de usuário.
    assert "\nUSER " not in dockerfile
    assert "APP_DATA_DIR=/data/db" in dockerfile and "APP_STORAGE_DIR=/data/storage" in dockerfile


def test_entrypoint_troca_para_usuario_sem_privilegios():
    raw = (ROOT / "docker-entrypoint.sh").read_bytes()
    assert b"\r" not in raw, "o script precisa de final de linha LF (CRLF quebra no Linux)"
    script = raw.decode("utf-8")
    assert script.startswith("#!/bin/sh")
    assert "setpriv --reuid=10001 --regid=10001" in script
    assert script.rstrip().endswith('exec "$@"')


def test_procfile_usa_a_porta_do_railway():
    assert "--port $PORT" in (ROOT / "Procfile").read_text(encoding="utf-8")


def test_dados_locais_e_segredos_fora_da_imagem():
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    for name in (".env", "data", "storage", "tests"):
        assert name in ignored
