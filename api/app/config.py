import logging
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Literal

import yaml

log = logging.getLogger(__name__)

# Opciones de la cola de POST /document de cada impresora IPP (1-dic-2026, cola_ipp.py). Van en la clave colas_ipp de printers.yml, al nivel
# de printers y nunca dentro de la lista: el código anterior (db39d6c) revienta con una clave que no conoce dentro de una impresora
# (TypeError en PrinterConfig(**item)) e ignora una clave nueva de nivel superior. Así el mismo printers.yml sirve para ir y volver.
CLAVES_COLA_IPP = ("ipp_format", "ipp_pwg_type", "ipp_busy_retry_s", "ipp_timeout_s", "espera_impresora_max_s")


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
    # IPP, POST /document (1-dic-2026): la cola de cada impresora IPP (cola_ipp.py). Se leen SOLO de colas_ipp en printers.yml
    # (colas_ipp: {brother: {ipp_format: image/jpeg}}); sin esa clave, todo como antes.
    #   ipp_format: "auto" (la cascada PDF → PostScript → JPEG, un trabajo por hoja), "image/jpeg" (directo a JPEG sin probar PDF ni
    #               PostScript, un trabajo por hoja) o "image/pwg-raster" (el documento entero en UN trabajo, A4 a 300 dpi: así nada de
    #               otro computador se mete entre sus hojas; probarlo en papel antes de dejarlo).
    #   ipp_pwg_type: "srgb_8" (color, como el JPEG) o "sgray_8" (gris). Solo con image/pwg-raster.
    #   ipp_busy_retry_s: hasta cuántos segundos se repite una hoja si la impresora dice ocupada (0x0507) o no abre la conexión.
    #   ipp_timeout_s: espera de la respuesta a cada trabajo. Pasado eso, la hoja queda sin_respuesta (pudo haber salido).
    #   espera_impresora_max_s: antes de cada trabajo se consulta el estado de la impresora (Get-Printer-Attributes) y se espera, sin
    #               mandar nada, mientras esté imprimiendo otra cosa o detenida (sin papel, atasco, tapa). Hasta cuántos segundos
    #               (desde la hoja 2 de un documento con copias, 15 s más por cada copia de más). 0 = sin consulta, como antes del
    #               contrato v2. Una impresora que no contesta no espera esto: antes de la primera hoja, a la tercera consulta
    #               seguida sin respuesta es impresora_no_responde.
    ipp_format: str = "auto"
    ipp_pwg_type: str = "srgb_8"
    ipp_busy_retry_s: float = 45.0
    ipp_timeout_s: float = 120.0
    espera_impresora_max_s: float = 60.0


_CAMPOS_DE_LA_LISTA = tuple(f.name for f in fields(PrinterConfig) if f.name not in CLAVES_COLA_IPP)


def load_printers(path: str | None = None) -> dict[str, PrinterConfig]:
    path = path or os.environ.get("CONFIG_PATH", "/app/config/printers.yml")
    p = Path(path)
    if not p.exists():
        return {}
    data = yaml.safe_load(p.read_text()) or {}
    printers: dict[str, PrinterConfig] = {}
    for item in data.get("printers", []) or []:
        # 1-dic-2026: una clave que no se conoce se ignora con un aviso en el registro, en vez de botar el servicio entero (con él, las
        # térmicas). Las ipp_* dentro de la lista también: van en colas_ipp, para que el código anterior siga arrancando.
        sobran = [k for k in item if k not in _CAMPOS_DE_LA_LISTA]
        if sobran:
            nota = "; las opciones de la cola van en colas_ipp" if any(k in CLAVES_COLA_IPP for k in sobran) else ""
            log.warning(f"printers.yml: la impresora '{item.get('id')}' trae claves que no se usan ({', '.join(map(str, sobran))}), "
                        f"se ignoran{nota}")
        cfg = PrinterConfig(**{k: v for k, v in item.items() if k in _CAMPOS_DE_LA_LISTA})
        printers[cfg.id] = cfg
    _aplicar_colas_ipp(data.get("colas_ipp"), printers)
    return printers


def _aplicar_colas_ipp(colas, printers: dict[str, PrinterConfig]) -> None:
    """colas_ipp: {id de impresora: {opción: valor}}. Lo que no calza se avisa en el registro y se ignora: nunca bota el servicio."""
    if colas is None:
        return
    if not isinstance(colas, dict):
        log.warning("printers.yml: colas_ipp debe ser {id de impresora: {opción: valor}}; se ignora")
        return
    for pid, opciones in colas.items():
        cfg = printers.get(str(pid))
        if cfg is None or cfg.protocol != "ipp":
            log.warning(f"printers.yml: colas_ipp.{pid} no es una impresora ipp de printers; se ignora")
            continue
        if not isinstance(opciones, dict):
            log.warning(f"printers.yml: colas_ipp.{pid} debe ser {{opción: valor}}; se ignora")
            continue
        for clave, valor in opciones.items():
            if clave in CLAVES_COLA_IPP:
                setattr(cfg, clave, valor)
            else:
                log.warning(f"printers.yml: colas_ipp.{pid}.{clave} no existe; se ignora. Valen: {', '.join(CLAVES_COLA_IPP)}")


def api_token() -> str | None:
    token = os.environ.get("API_TOKEN", "").strip()
    return token or None
