import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml


@dataclass
class PrinterConfig:
    id: str
    name: str
    device: str
    model: str = "xp-420b"
    # "tspl"   → etiquetas térmicas (Xprinter XP-420B y similares)
    # "escpos" → recibos de punto de venta (POS-80xx, POS-58xx, EPSON TM-*, etc.)
    # "ipp"    → impresora WiFi/red con IPP nativo (Brother, EPSON, HP)
    #            En este caso `device` debe ser una URI ipp://host:port/path
    protocol: Literal["tspl", "escpos", "ipp"] = "tspl"
    # TSPL
    dots_per_mm: int = 8
    default_width_mm: float = 100.0
    default_height_mm: float = 60.0
    default_gap_mm: float = 2.0
    default_density: int = 8
    default_speed: int = 4
    # ESC/POS — encabezado fijo de la empresa prependado a cada recibo
    # (razón social, RUT, giro, dirección, web). Primera línea sale en
    # bold + doble ancho, el resto en tamaño normal. Vacío = sin header.
    company_header: list[str] = field(default_factory=list)
    # 26-nov-2026: revisar el estado del puerto (LPGETSTATUS de usblp) antes y después de imprimir un PDF de etiqueta. Sin papel, tapa abierta o
    # error: no se manda (503). La POS-9200L respondió 0x18 lista (24-nov-2026). Solo para las impresoras que lo piden en printers.yml.
    check_paper: bool = False
    # IPP, POST /document (1-dic-2026). Cada impresora IPP tiene su cola: un documento a la vez, en orden de llegada (cola_ipp.py).
    # Sin estas claves en printers.yml, los formatos quedan como antes (la cascada PDF → PostScript → JPEG).
    #   ipp_format: "auto" (la cascada, un trabajo por hoja en JPEG), "image/jpeg" (directo a JPEG sin probar PDF ni PostScript,
    #               un trabajo por hoja) o "image/pwg-raster" (el documento entero en UN trabajo, A4 a 300 dpi: así nada de otro
    #               computador se mete entre sus hojas; probarlo en papel antes de dejarlo).
    #   ipp_pwg_type: "srgb_8" (color, como el JPEG) o "sgray_8" (gris). Solo con image/pwg-raster.
    #   ipp_busy_retry_s: hasta cuántos segundos se repite una hoja si la impresora dice ocupada (0x0507) o no abre la conexión.
    #   ipp_timeout_s: espera de la respuesta a cada trabajo (antes 30 s). La Brother no contesta mientras imprime lo anterior.
    ipp_format: str = "auto"
    ipp_pwg_type: str = "srgb_8"
    ipp_busy_retry_s: float = 45.0
    ipp_timeout_s: float = 120.0


def load_printers(path: str | None = None) -> dict[str, PrinterConfig]:
    path = path or os.environ.get("CONFIG_PATH", "/app/config/printers.yml")
    p = Path(path)
    if not p.exists():
        return {}
    data = yaml.safe_load(p.read_text()) or {}
    printers: dict[str, PrinterConfig] = {}
    for item in data.get("printers", []):
        cfg = PrinterConfig(**item)
        printers[cfg.id] = cfg
    return printers


def api_token() -> str | None:
    token = os.environ.get("API_TOKEN", "").strip()
    return token or None
