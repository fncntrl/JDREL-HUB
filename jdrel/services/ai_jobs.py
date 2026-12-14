"""Atendimentos com a IA trabalhando agora (análise ou geração do SGD).

Se a pessoa recarrega a página ou abre o atendimento pela Base enquanto o
Gemini ainda responde, a tela mostra "gerando…" e espera, em vez de
parecer que o registro não foi gerado (e de pedir tudo de novo)."""

from __future__ import annotations

from contextlib import contextmanager
import threading
from typing import Iterator

_running: dict[str, int] = {}
_lock = threading.Lock()


@contextmanager
def ai_job(attendance_id: str) -> Iterator[None]:
    with _lock:
        _running[attendance_id] = _running.get(attendance_id, 0) + 1
    try:
        yield
    finally:
        with _lock:
            left = _running.get(attendance_id, 1) - 1
            if left > 0:
                _running[attendance_id] = left
            else:
                _running.pop(attendance_id, None)


def ai_running(attendance_id: str) -> bool:
    with _lock:
        return attendance_id in _running
