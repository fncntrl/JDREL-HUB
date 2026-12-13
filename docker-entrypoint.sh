#!/bin/sh
# Entrada do container: prepara as pastas de dados e roda o site sem root.
#
# O Volume do Railway é montado como root; o site roda como "appuser"
# (uid 10001), que precisa gravar o banco e as gravações em /data.
set -e

DATA_DIR="${APP_DATA_DIR:-/data/db}"
STORAGE_DIR="${APP_STORAGE_DIR:-/data/storage}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA_DIR" "$STORAGE_DIR"
    # Só as pastas (não recursivo): os arquivos dentro já são criados pelo appuser.
    chown appuser:appuser /data "$DATA_DIR" "$STORAGE_DIR" 2>/dev/null || true
    if command -v setpriv >/dev/null 2>&1; then
        exec setpriv --reuid=10001 --regid=10001 --clear-groups -- "$@"
    fi
    echo "aviso: setpriv não encontrado; o site vai rodar como root" >&2
fi

exec "$@"
