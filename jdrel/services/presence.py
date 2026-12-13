"""Presença online/offline dos usuários (sinal de cada aba aberta)."""

from __future__ import annotations

import threading
import time

# Cada aba aberta envia um sinal a cada 25 s. Ao fechar a aba, o navegador
# avisa a saída; se o aviso se perder (queda, PC desligado), a aba deixa de
# contar como online depois de PRESENCE_TIMEOUT segundos sem sinal.
PRESENCE_TIMEOUT = 90

_presence: dict[str, dict[str, float]] = {}

_presence_saved: dict[str, float] = {}

_presence_lock = threading.Lock()


def presence_clear(user_id: str) -> None:
    with _presence_lock:
        _presence.pop(user_id, None)


def presence_online(user_id: str) -> bool:
    limit = time.monotonic() - PRESENCE_TIMEOUT

    with _presence_lock:
        tabs = _presence.get(user_id, {})

        for tab_id in [t for t, seen in tabs.items() if seen < limit]:
            tabs.pop(tab_id, None)

        return bool(tabs)
