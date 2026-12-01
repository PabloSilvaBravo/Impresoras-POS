"""Pruebas de la cola de /document sin papel: una impresora IPP falsa y un servidor de PDF, los dos en 127.0.0.1."""

from __future__ import annotations

import os

import pytest

# Antes de importar la app: sin printers.yml ni token (cada prueba arma sus impresoras).
os.environ["CONFIG_PATH"] = "/nonexistent/printers.yml"
os.environ["API_TOKEN"] = ""

from app import cola_ipp, main  # noqa: E402
from app.config import PrinterConfig  # noqa: E402,F401
from app.printers import PrinterManager  # noqa: E402

from falsos import ImpresoraFalsa, ServidorPDF  # noqa: E402


# ── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture
def impresora():
    imp = ImpresoraFalsa()
    yield imp
    imp.cerrar()


@pytest.fixture
def pdfs():
    srv = ServidorPDF()
    yield srv
    srv.cerrar()


@pytest.fixture
def pi(monkeypatch):
    """La app con colas nuevas y esperas cortas. pi.usar(PrinterConfig, ...) define las impresoras."""
    monkeypatch.setattr(main, "_colas", cola_ipp.ColasIPP())
    monkeypatch.setattr(cola_ipp, "ESPERAS_S", (0.05, 0.1, 0.2))
    monkeypatch.setattr(cola_ipp, "TIMEOUT_CONEXION_S", 1.0)
    monkeypatch.setattr(cola_ipp, "CONSULTA_CADA_S", 0.05)
    monkeypatch.setattr(cola_ipp, "CONSULTA_TIMEOUT_S", 1.0)
    monkeypatch.setattr(cola_ipp, "CONSULTA_CONEXION_S", 1.0)
    monkeypatch.setattr(cola_ipp, "CONSULTA_SIN_RESPUESTA_CADA_S", 0.1)

    class Pi:
        app = main.app

        def usar(self, *cfgs: PrinterConfig) -> None:
            monkeypatch.setattr(main, "_manager", PrinterManager({c.id: c for c in cfgs}))

        @property
        def colas(self):
            return main._colas

    return Pi()
