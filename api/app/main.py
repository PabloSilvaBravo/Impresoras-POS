import logging
import os
import signal
import threading
import time
from typing import Literal

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import cola_ipp, ted_extractor
from .config import api_token, load_printers
from .escpos_render import build_receipt
from .models import DocumentSpec, LabelSpec, PdfLabelSpec, PrinterPublic, RawPayload, ReceiptSpec
from .printers import PrinterManager, detect_usb_printers, estado_papel, resolver_dispositivo
from .tspl import build_label
from .tspl_pdf import build_pdf_label

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "info").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
# 1-dic-2026: httpx anota en INFO cada pedido con el enlace completo, y el enlace de un PDF del dashboard lleva su llave. Desde ahora
# solo sus advertencias: el registro nombra el host del PDF y nunca el enlace.
logging.getLogger("httpx").setLevel(logging.WARNING)

app = FastAPI(title="Impresoras POS", version="0.1.0")
_manager = PrinterManager(load_printers())
_expected_token = api_token()
_colas = cola_ipp.ColasIPP()   # 1-dic-2026: la cola de /document de cada impresora IPP

# Al detener el contenedor (deploy, restart), medido el 1-dic-2026 con uvicorn 0.32. Docker manda SIGTERM y, si el proceso sigue
# vivo a los 100 s (stop_grace_period en docker-compose.yml), SIGKILL: ahí se corta todo, sin registro. Lo que pasa antes, en orden:
#   1. uvicorn deja de aceptar conexiones y espera las peticiones en curso, también las de quien ya colgó (uvicorn no cancela una
#      petición cuando el cliente se va, y un /document espera su documento), hasta --timeout-graceful-shutdown 90 (CMD del
#      Dockerfile). Pasado eso las cancela: quien siga conectado recibe un 500 (para el dashboard, sin confirmar), el registro anota
#      «Exception in ASGI application» con un CancelledError, y el documento sigue en la cola. La cola trabaja durante todo este paso.
#      Sin ese tope, uvicorn esperaba sin límite y el SIGKILL de los 100 s podía llegar antes del paso 2.
#   2. Recién entonces corre _shutdown_drenar_colas: la cola sigue con lo que le queda hasta completar APAGADO_MAX_S desde el
#      SIGTERM, y después se detiene: lo que seguía en espera responde servicio_detenido (no se mandó) y una hoja en vuelo queda
#      sin_respuesta. Antes esperaba 90 s contados desde aquí, y con el paso 1 encima el SIGKILL la cortaba a medias.
# Por eso el plazo de drenar se cuenta desde el SIGTERM (que se anota al llegar) y no desde que empieza el paso 2.
try:
    APAGADO_MAX_S = float(os.environ.get("APAGADO_MAX_S", "95"))   # solo las pruebas lo cambian
except ValueError:
    APAGADO_MAX_S = 95.0
DRENAR_SIN_SENAL_S = 90.0   # si no se supo cuándo llegó el SIGTERM (otro servidor, otra señal): como antes
_apagado_desde: float | None = None


def _anotar_sigterm() -> None:
    """Anota cuándo llega el SIGTERM y se lo pasa a uvicorn tal cual (uvicorn pone su manejador antes de arrancar la app y lo saca al
    terminar). Solo en el hilo principal, que es donde corre uvicorn."""
    if threading.current_thread() is not threading.main_thread():
        return
    anterior = signal.getsignal(signal.SIGTERM)
    if not callable(anterior):
        return

    def al_recibir(sig, frame):
        global _apagado_desde
        if _apagado_desde is None:
            _apagado_desde = time.monotonic()
        anterior(sig, frame)

    signal.signal(signal.SIGTERM, al_recibir)


@app.on_event("startup")
async def _startup_anotar_sigterm() -> None:
    _anotar_sigterm()


@app.on_event("startup")
async def _startup_cleanup_ted_cache() -> None:
    """Limpia cache vencido de TED al arrancar el servicio (LRU + TTL)."""
    try:
        removed = ted_extractor.cleanup_cache()
        if removed:
            logging.getLogger(__name__).info(f"TED cache cleanup: borrados {removed} archivos")
    except Exception as e:
        logging.getLogger(__name__).warning(f"TED cache cleanup falló: {e}")


@app.on_event("shutdown")
async def _shutdown_drenar_colas() -> None:
    """Al apagar (deploy, restart), después de que uvicorn esperó o cortó las peticiones abiertas: la cola de /document sigue con lo
    que tiene hasta completar APAGADO_MAX_S desde el SIGTERM, para no cortar un documento a medias, y después se detiene."""
    if _apagado_desde is not None:
        queda = APAGADO_MAX_S - (time.monotonic() - _apagado_desde)
    else:
        queda = DRENAR_SIN_SENAL_S
    await _colas.drenar(max(0.0, queda))


def auth(authorization: str | None = Header(default=None)) -> None:
    if not _expected_token:
        return
    expected = f"Bearer {_expected_token}"
    if authorization != expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido",
        )


@app.get("/health")
async def health() -> dict:
    # colas: por impresora IPP usada desde el arranque, si hay un documento en curso y cuántos esperan (para desplegar sin cortar nada).
    return {"ok": True, "printers": len(_manager.printers), "colas": _colas.estado()}


@app.get("/printers", response_model=list[PrinterPublic], dependencies=[Depends(auth)])
def list_printers() -> list[PrinterPublic]:
    return [
        PrinterPublic(
            id=p.id,
            name=p.name,
            model=p.model,
            device=p.device,
            available=_manager.is_available(p.id),
            protocol=p.protocol,
        )
        for p in _manager.printers.values()
    ]


@app.get("/printers/discover", dependencies=[Depends(auth)])
def discover() -> dict:
    return {"devices": detect_usb_printers()}


@app.post("/print/{printer_id}", dependencies=[Depends(auth)])
async def print_label(printer_id: str, spec: LabelSpec) -> dict:
    cfg = _manager.printers.get(printer_id)
    if not cfg:
        raise HTTPException(404, f"Impresora '{printer_id}' no encontrada")
    if cfg.protocol != "tspl":
        raise HTTPException(
            422,
            f"Impresora '{printer_id}' usa protocolo '{cfg.protocol}'. "
            f"Para recibos ESC/POS usa POST /receipt/{printer_id}.",
        )
    if not _manager.is_available(printer_id):
        raise HTTPException(503, f"Dispositivo {cfg.device} no disponible")
    payload = build_label(spec, cfg)
    await _manager.send(printer_id, payload)
    return {"status": "printed", "bytes": len(payload), "copies": spec.copies}


@app.post("/print/{printer_id}/raw", dependencies=[Depends(auth)])
async def print_raw(printer_id: str, body: RawPayload) -> dict:
    cfg = _manager.printers.get(printer_id)
    if not cfg:
        raise HTTPException(404, f"Impresora '{printer_id}' no encontrada")
    if not _manager.is_available(printer_id):
        raise HTTPException(503, f"Dispositivo {cfg.device} no disponible")
    payload = body.data.encode("utf-8") if isinstance(body.data, str) else body.data
    await _manager.send(printer_id, payload)
    return {"status": "printed", "bytes": len(payload)}


PDF_MAX_BYTES = 8 * 1024 * 1024
ESPERA_IMPRESORA_S = 25.0
_esperando: set = set()   # escrituras que siguen esperando a la impresora (se guarda la referencia para que no se pierdan)


@app.post("/print-pdf/{printer_id}", dependencies=[Depends(auth)])
async def print_pdf_label(printer_id: str, spec: PdfLabelSpec) -> dict:
    """PDF de etiqueta (una por página) a una térmica TSPL como mapa de bits."""
    import asyncio as _asyncio
    import base64 as _b64

    import httpx as _httpx

    cfg = _manager.printers.get(printer_id)
    if not cfg:
        raise HTTPException(404, f"Impresora '{printer_id}' no encontrada")
    if cfg.protocol != "tspl":
        raise HTTPException(422, f"Impresora '{printer_id}' usa protocolo '{cfg.protocol}'; /print-pdf es para tspl.")
    if (spec.pdf_url is None) == (spec.pdf_base64 is None):
        raise HTTPException(422, "Manda pdf_url o pdf_base64, uno de los dos.")
    if not _manager.is_available(printer_id):
        raise HTTPException(503, f"Dispositivo {cfg.device} no disponible")
    if spec.pdf_url is not None:
        try:
            async with _httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                r = await client.get(spec.pdf_url)
                r.raise_for_status()
                pdf = r.content
        except _httpx.HTTPError as e:
            raise HTTPException(502, f"Error descargando PDF: {type(e).__name__}")
    else:
        try:
            pdf = _b64.b64decode(spec.pdf_base64, validate=True)
        except Exception:
            raise HTTPException(422, "pdf_base64 no es base64 válido")
    if len(pdf) > PDF_MAX_BYTES:
        raise HTTPException(413, "El PDF pesa más de 8 MB")
    if pdf[:5] != b"%PDF-":
        raise HTTPException(422, "No es un PDF")
    if cfg.check_paper:
        lista, motivo = estado_papel(resolver_dispositivo(cfg.device))
        if not lista:
            logging.getLogger(__name__).warning(f"print-pdf {printer_id}: no se manda, {motivo}")
            raise HTTPException(503, f"Impresora no lista: {motivo}")
    try:
        payload, paginas = await _asyncio.to_thread(build_pdf_label, pdf, cfg, spec.copies, spec.density, spec.speed, spec.invert_blocks, spec.threshold)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        logging.getLogger(__name__).exception("print-pdf: no se pudo convertir")
        raise HTTPException(500, f"No se pudo convertir el PDF: {type(e).__name__}")
    if cfg.check_paper:
        # 26-nov-2026, medido en la tienda: con la tapa abierta la POS-9200L sigue diciendo 0x18 (lista) por USB, pero no recibe datos: la escritura
        # queda esperando y la etiqueta sale sola al cerrar la tapa. Si ya hay una esperando, esta no se manda (503: se sabe que no salió). Si esta no
        # entra en ESPERA_IMPRESORA_S, se responde 202 waiting_printer y la escritura sigue en segundo plano: saldrá al cerrar, no hay que reenviarla.
        lock = _manager._locks.get(printer_id)
        if lock is not None and lock.locked():
            raise HTTPException(503, "Impresora no lista: tapa abierta o sin papel, hay una etiqueta esperando")
        tarea = _asyncio.create_task(_manager.send(printer_id, payload))
        hecho, _ = await _asyncio.wait({tarea}, timeout=ESPERA_IMPRESORA_S)
        if not hecho:
            logging.getLogger(__name__).warning(f"print-pdf {printer_id}: la impresora no recibe hace {ESPERA_IMPRESORA_S} s; la etiqueta queda esperando")
            _esperando.add(tarea)
            tarea.add_done_callback(_esperando.discard)
            return JSONResponse(status_code=202, content={"status": "waiting_printer", "pages": paginas, "copies": spec.copies,
                "detail": "la impresora no recibe (tapa abierta o sin papel); la etiqueta sale sola al cerrarla"})
        tarea.result()
    else:
        await _manager.send(printer_id, payload)
    respuesta = {"status": "printed", "bytes": len(payload), "pages": paginas, "copies": spec.copies}
    if cfg.check_paper:
        # Lo que tarda en salir el papel (unos 4 s por etiqueta a velocidad 4) y se mira de nuevo: si se acabó el papel a medias, el dashboard no la da por impresa.
        await _asyncio.sleep(min(20.0, 2.0 + 4.0 * paginas * spec.copies))
        lista, motivo = estado_papel(resolver_dispositivo(cfg.device))
        respuesta["paper_ok_after"] = lista
        respuesta["status_after"] = motivo
    return respuesta


@app.post("/receipt/{printer_id}", dependencies=[Depends(auth)])
async def print_receipt(printer_id: str, spec: ReceiptSpec) -> dict:
    cfg = _manager.printers.get(printer_id)
    if not cfg:
        raise HTTPException(404, f"Impresora '{printer_id}' no encontrada")
    if cfg.protocol != "escpos":
        raise HTTPException(
            422,
            f"Impresora '{printer_id}' usa protocolo '{cfg.protocol}'. "
            f"Para etiquetas TSPL usa POST /print/{printer_id}.",
        )
    if not _manager.is_available(printer_id):
        raise HTTPException(503, f"Dispositivo {cfg.device} no disponible")

    # Si hay TED, asegurar que esté cacheado antes del render. El prefetch
    # async pudo haberlo generado ya; en el peor caso, esto bloquea 1-3s.
    # Si falla, no abortamos: build_receipt usará fallback de texto.
    ted_status = "n/a"
    if spec.ted is not None:
        try:
            await ted_extractor.get_or_cache(
                spec.ted.venta_id,
                spec.ted.pdf_url,
                spec.ted.template,
                target_width=spec.ted.target_width_px,
            )
            ted_status = "cached"
        except Exception as e:
            logging.getLogger(__name__).warning(
                f"TED extract fail venta_id={spec.ted.venta_id}: {e}"
            )
            ted_status = f"failed: {type(e).__name__}"

    payload = build_receipt(spec, cfg)
    await _manager.send(printer_id, payload)
    return {
        "status": "printed",
        "bytes": len(payload),
        "copies": spec.copies,
        "ted": ted_status,
    }


# ── IPP: imprimir PDF en impresora de red (Brother, EPSON, etc.) ────────────

@app.post("/document/{printer_id}", dependencies=[Depends(auth)])
async def print_document(printer_id: str, spec: DocumentSpec) -> dict:
    """
    Baja un PDF desde la URL y lo imprime en la impresora IPP indicada (facturas, albaranes y hojas A4 en la Brother).

    1-dic-2026: pasa por la cola de la impresora (cola_ipp.py): un documento a la vez, en orden de llegada, sin rechazar por
    ocupada, y aunque quien llamó cuelgue el documento sale completo. Antes de cada hoja espera, sin mandar nada, mientras la
    impresora imprime otra cosa o está detenida; si antes de la primera hoja no contesta 3 consultas seguidas (apagada o sin red),
    503 impresora_no_responde sin haber mandado nada. Con espera_max_s, si la primera hoja no alcanza a salir en ese plazo, no se
    manda nada (503 ocupada_agotada, resultado_desconocido false). Éxito: 200 como antes, más espera_cola_s, espera_impresora_s y
    reintentos. Falla: 503 (nunca 502, que Cloudflare tapa) con detail {codigo, paginas_total, paginas_enviadas, pagina_fallida,
    resultado_desconocido, mensaje, estado_impresora, razones}; las dos últimas dicen, con ocupada_agotada, si la impresora estaba
    "ocupada" o "detenida" y por qué (media-empty, media-jam, cover-open). Con resultado_desconocido false se sabe que no salió nada
    del documento.

    El servicio nunca cachea el PDF: cada impresión baja el PDF de nuevo.
    """
    cfg = _manager.printers.get(printer_id)
    if not cfg:
        raise HTTPException(404, f"Impresora '{printer_id}' no encontrada")
    if cfg.protocol != "ipp":
        raise HTTPException(
            422,
            f"Impresora '{printer_id}' usa protocolo '{cfg.protocol}'. "
            f"Para PDFs por red usa una impresora con protocol=ipp.",
        )
    try:
        return await _colas.imprimir(cfg, spec)
    except cola_ipp.FallaDocumento as falla:
        raise HTTPException(503, detail=falla.detalle())


# ── TED Prefetch ─────────────────────────────────────────────────────────────

class TedPrefetchBody(BaseModel):
    pdf_url: str
    template: Literal["boleta", "factura"]
    target_width_px: int | None = None


@app.post("/ted/prefetch/{venta_id}", dependencies=[Depends(auth)])
async def ted_prefetch(venta_id: int, body: TedPrefetchBody, bg: BackgroundTasks) -> dict:
    """
    Pre-genera el bitmap del TED en background. Llamar desde el dashboard
    inmediatamente tras emitir una venta — así cuando el cajero apriete
    "Imprimir", el TED ya está cacheado y la impresión es instantánea.

    Responde 202 inmediato — el procesamiento corre asíncrono.
    """
    bg.add_task(_safe_prefetch, venta_id, body.pdf_url, body.template, body.target_width_px)
    return {"accepted": True, "venta_id": venta_id}


async def _safe_prefetch(
    venta_id: int,
    pdf_url: str,
    template: str,
    target_width: int | None = None,
) -> None:
    """Wrapper que loguea errores sin propagarlos (es background task)."""
    try:
        await ted_extractor.get_or_cache(venta_id, pdf_url, template, target_width)
        logging.getLogger(__name__).info(f"TED prefetched venta_id={venta_id} tw={target_width}")
    except Exception as e:
        logging.getLogger(__name__).warning(
            f"TED prefetch fail venta_id={venta_id}: {type(e).__name__}: {e}"
        )
