"""Las térmicas no cambian con la cola de /document: cada endpoint escribe al dispositivo lo mismo que antes, sin pasar por la cola.
El dispositivo es un archivo en una carpeta temporal (PrinterManager lo abre igual que /dev/usb/lpN)."""

from __future__ import annotations

import asyncio
import base64

from app.config import PrinterConfig
from app.escpos_render import build_receipt
from app.models import LabelSpec, ReceiptSpec
from app.tspl import build_label
from app.tspl_pdf import build_pdf_label
from falsos import cliente, hacer_pdf


def _dispositivo(tmp_path, nombre):
    d = tmp_path / nombre
    d.write_bytes(b"")
    return d


def test_tspl_print_raw_y_print_pdf_escriben_lo_mismo_que_antes(pi, tmp_path):
    dev = _dispositivo(tmp_path, "lp0")
    cfg = PrinterConfig(id="etiquetas", name="XP-410B", device=str(dev), protocol="tspl", model="xp-410b",
                        default_width_mm=100, default_height_mm=150)
    pi.usar(cfg)
    etiqueta = {"copies": 2, "elements": [
        {"type": "text", "x_mm": 5, "y_mm": 5, "content": "Pedido 123"},
        {"type": "barcode", "x_mm": 5, "y_mm": 20, "content": "POS-000123"},
        {"type": "qrcode", "x_mm": 60, "y_mm": 20, "content": "https://example.com/1"},
    ]}
    pdf = hacer_pdf(2, "Etiqueta")

    async def prueba(ruta, cuerpo):
        dev.write_bytes(b"")
        async with cliente(pi.app) as c:
            r = await c.post(ruta, json=cuerpo)
        return r, dev.read_bytes()

    r, escrito = asyncio.run(prueba("/print/etiquetas", etiqueta))
    assert r.status_code == 200 and escrito == build_label(LabelSpec(**etiqueta), cfg)

    r, escrito = asyncio.run(prueba("/print/etiquetas/raw", {"data": "SIZE 100 mm,150 mm\r\nCLS\r\nPRINT 1\r\n"}))
    assert r.status_code == 200 and escrito == b"SIZE 100 mm,150 mm\r\nCLS\r\nPRINT 1\r\n"

    r, escrito = asyncio.run(prueba("/print-pdf/etiquetas", {"pdf_base64": base64.b64encode(pdf).decode()}))
    esperado, paginas = build_pdf_label(pdf, cfg, 1, None, None, False, None)
    assert r.status_code == 200, r.text
    assert escrito == esperado and r.json()["pages"] == paginas == 2

    assert pi.colas.estado() == {}  # ninguna térmica pasó por la cola de /document


def test_receipt_escpos_escribe_lo_mismo_que_antes(pi, tmp_path):
    dev = _dispositivo(tmp_path, "pos8370")
    cfg = PrinterConfig(id="punto_de_venta", name="POS-8370", device=str(dev), protocol="escpos", model="pos-8370",
                        company_header=["Empresa de prueba", "RUT 11.111.111-1"])
    pi.usar(cfg)
    recibo = {"title": "BOLETA", "subtitle": "Folio 1", "items": [{"name": "Arduino", "qty": 2, "unit_price": 1000, "total": 2000}],
              "totals": [{"label": "TOTAL", "amount": 2000, "bold": True}], "footer_lines": ["Gracias"]}

    async def prueba():
        async with cliente(pi.app) as c:
            return await c.post("/receipt/punto_de_venta", json=recibo)

    r = asyncio.run(prueba())
    assert r.status_code == 200, r.text
    assert dev.read_bytes() == build_receipt(ReceiptSpec(**recibo), cfg)
    assert r.json()["ted"] == "n/a"
    assert pi.colas.estado() == {}
