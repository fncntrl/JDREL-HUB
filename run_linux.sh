#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "Arquivo .env criado. Edite ADMIN_PASSWORD e execute ./run_linux.sh novamente."
  exit 0
fi
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  rm -f .venv/.requirements.stamp
fi
# Instala as dependências somente quando requirements.txt mudar.
if ! cmp -s requirements.txt .venv/.requirements.stamp; then
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
  cp requirements.txt .venv/.requirements.stamp
fi
.venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8000
