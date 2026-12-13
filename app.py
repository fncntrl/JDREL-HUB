"""Ponto de entrada do JDREL HUB (uvicorn app:app).

O código fica organizado no pacote jdrel/ — veja jdrel/main.py.
"""

from jdrel.main import app

__all__ = ["app"]
