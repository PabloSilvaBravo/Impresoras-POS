"""Cola de POST /document por impresora IPP (1-dic-2026; contrato v2 con el dashboard el mismo día).

Medido en la Pi el 1-dic-2026: /document mandaba las hojas de un PDF apenas llegaba la petición, cada una como un Print-Job aparte
y sin cola ni candado, así que dos documentos a la vez salían con las hojas intercaladas. Una hoja que fallaba cortaba las que
seguían, sin reintento, y la respuesta era un 502 que Cloudflare tapa. Medido en la Brother: nunca contesta server-error-busy
(0x0507), retiene la respuesta de un Print-Job mientras imprime (hoja 1 mediana 0,95 s; hojas 2 en adelante mediana 9,4 s, máx.
12,7 s) y sí contesta Get-Printer-Attributes mientras imprime (printer-state 3 idle, 4 processing, 5 stopped). Desde ahora:

- Una cola por impresora, en orden de llegada, un documento a la vez. Nunca rechaza por estar ocupada: el documento espera su turno.
- Lo manda el trabajador de la cola, una tarea aparte de la petición: si quien pidió cuelga (Cloudflare corta a los 100 s), el
  documento sale igual, completo. El turno se suelta recién cuando la impresora aceptó la última hoja, o cuando el documento falló.
- El PDF se baja (y, con formato fijo, se convierte) apenas llega la petición, mientras espera su turno. La bajada tiene un tope total
  de 30 s, cada pdfinfo y pdftoppm uno de 60 s, y el turno espera la preparación hasta 90 s: si no está, responde bajada_fallida o
  conversion_fallida (no salió nada) y pasa al siguiente. La cola nunca queda detenida por un documento.
- Antes de cada Print-Job consulta el estado de la impresora y espera, sin mandar nada, mientras imprime otra cosa (por ejemplo,
  lo que manda Simón desde su computador) o está detenida (sin papel, atasco, tapa), hasta espera_impresora_max_s (60 s). Desde la
  hoja 2 de un documento con copias, el tope sube SEG_POR_COPIA (15 s) por cada copia de más: la impresora sigue con las copias de
  la hoja anterior. Esa espera larga es solo para una impresora que contesta: si antes de la primera hoja no contesta 3 consultas
  seguidas (apagada o sin red, unos 5 a 10 s), responde impresora_no_responde sin haber mandado nada.
- espera_max_s del pedido (opcional): si el documento no alcanzó a mandar su primera hoja dentro de ese plazo, contado desde que
  llegó, no se manda nada y responde ocupada_agotada con resultado_desconocido false. Si vence en la cola, responde en ese momento.
  Una vez que salió la primera hoja, el documento sigue hasta el final (cortarlo dejaría medio documento en la bandeja).
- Una hoja se repite solo si la impresora contesta server-error-busy (0x0507) o no abre la conexión (no se mandó nada), con esperas
  crecientes hasta ipp_busy_retry_s (45 s). Lo que la impresora pudo haber aceptado no se repite: nunca hay hojas dobles.
- Las fallas responden 503 con detail = FallaDocumento.detalle() (codigo, paginas_total, paginas_enviadas, pagina_fallida,
  resultado_desconocido, mensaje, estado_impresora, razones). codigo: pagina_fallida (la impresora rechazó la hoja con un error
  IPP), sin_respuesta (la impresora recibió la hoja y no contestó a tiempo: pudo haber salido), ocupada_agotada,
  impresora_no_responde, bajada_fallida, conversion_fallida o servicio_detenido (el servicio se detuvo antes de mandarlo). Con
  ocupada_agotada, estado_impresora dice si la impresora estaba "ocupada" o "detenida" y razones trae sus printer-state-reasons
  sin el sufijo de gravedad (media-empty, media-jam, cover-open); si no fue la impresora (el PDF no estuvo listo a tiempo), null
  y []. Con los demás códigos, siempre null y []. El éxito, 200 como antes, más espera_cola_s, espera_impresora_s y reintentos.

La cola vive en memoria, en el único proceso de uvicorn (como siempre: nunca correr con varios workers). Al apagar, main.py espera
que se vacíe (drenar) con lo que queda de los 95 s desde el SIGTERM.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from io import BytesIO
from urllib.parse import urlsplit

import httpx

from . import ipp_client, pwg_raster
from .config import PrinterConfig
from .models import DocumentSpec

log = logging.getLogger(__name__)

FORMATOS = ("auto", "image/jpeg", "image/pwg-raster")
# Esperas entre intentos de una misma hoja (ocupada o sin conexión); pasada la última, se repite la última. Con 45 s de plazo:
# intentos a los 0, 1, 3, 7, 15, 30 y 45 s.
ESPERAS_S = (1.0, 2.0, 4.0, 8.0, 15.0)
TIMEOUT_CONEXION_S = 5.0   # para abrir la conexión con la impresora; lo demás es ipp_timeout_s
BAJADA_TIMEOUT_S = 15.0    # cada lectura de la bajada del PDF, como antes
BAJADA_MAX_S = 30.0        # la bajada entera: un servidor que manda de a gotas no la estira
POPPLER_TIMEOUT_S = 60     # cada pdfinfo y cada pdftoppm (pdf2image mata el proceso al vencer)
PREPARACION_MAX_S = 90.0   # lo que el turno espera que su documento termine de prepararse; si no, falla y pasa al siguiente
CONSULTA_CADA_S = 1.5      # Get-Printer-Attributes mientras la impresora imprime otra cosa o está detenida
CONSULTA_TIMEOUT_S = 5.0   # respuesta de cada consulta de estado
CONSULTA_CONEXION_S = 3.0  # para abrir la conexión de cada consulta de estado (en la red de la tienda conecta en milisegundos)
# La Brother apagada o sin red (1-dic-2026): antes de la primera hoja, a la tercera consulta seguida sin respuesta el documento
# responde impresora_no_responde, sin mandar nada, en vez de esperar espera_impresora_max_s. Tras una consulta sin respuesta la
# siguiente parte CONSULTA_SIN_RESPUESTA_CADA_S después de que partió esa (o altiro si tardó más): con la conexión rechazada, a los
# 5 s; con la Brother apagada (la red tarda unos 3 s en decir que no está, o vence CONSULTA_CONEXION_S), a los 9 s.
CONSULTAS_SIN_RESPUESTA = 3
CONSULTA_SIN_RESPUESTA_CADA_S = 2.5
SEG_POR_COPIA = 15.0       # desde la hoja 2, el tope de espera a la impresora sube esto por cada copia de más (hoja medida: 9,4 s)
JPEG_DPI = 200             # como antes
PS_TIMEOUT_S = 30.0

_ETAPAS = {
    "bajando": "el PDF seguía bajando",
    "leyendo": "el PDF se estaba leyendo",
    "esperando_conversion": "el PDF esperaba que terminara de convertirse otro documento",
    "convirtiendo": "el PDF se estaba convirtiendo",
    "lista": "el PDF ya estaba listo",
}

_avisados: set[str] = set()


_SUFIJOS_GRAVEDAD = ("-error", "-warning", "-report")


def razones_base(razones) -> list[str]:
    """printer-state-reasons sin "none", sin repetidas y sin el sufijo de gravedad de RFC 8011 §5.4.12 (-error, -warning, -report):
    media-empty-error → media-empty, cover-open-report → cover-open. Así las lee el dashboard."""
    out: list[str] = []
    for r in razones or ():
        r = str(r).strip().lower()
        for sufijo in _SUFIJOS_GRAVEDAD:
            if r.endswith(sufijo):
                r = r[:-len(sufijo)]
                break
        if r and r != "none" and r not in out:
            out.append(r)
    return out


class FallaDocumento(Exception):
    """Un documento que no salió completo. detalle() es el cuerpo del 503 (contrato con el dashboard, 1-dic-2026).

    estado_impresora y razones (1-dic-2026, campos estructurados de ocupada_agotada): "ocupada" (imprimía otra cosa, contestó 0x0507
    o el documento esperaba su turno detrás de otro) o "detenida" (printer-state stopped: sin papel, atasco, tapa), con razones como
    las da razones_base. None y [] cuando no fue la impresora o con otro código."""

    def __init__(self, codigo: str, mensaje: str, *, paginas_total: int = 0, paginas_enviadas: int = 0,
                 pagina_fallida: int | None = None, resultado_desconocido: bool = False,
                 estado_impresora: str | None = None, razones=()):
        super().__init__(mensaje)
        self.codigo = codigo
        self.mensaje = mensaje
        self.paginas_total = paginas_total
        self.paginas_enviadas = paginas_enviadas
        self.pagina_fallida = pagina_fallida
        self.resultado_desconocido = resultado_desconocido
        self.estado_impresora = estado_impresora if estado_impresora in ("ocupada", "detenida") else None
        self.razones = razones_base(razones) if self.estado_impresora else []

    def detalle(self) -> dict:
        return {
            "codigo": self.codigo,
            "paginas_total": self.paginas_total,
            "paginas_enviadas": self.paginas_enviadas,
            "pagina_fallida": self.pagina_fallida,
            "resultado_desconocido": self.resultado_desconocido,
            "mensaje": self.mensaje,
            "estado_impresora": self.estado_impresora,
            "razones": list(self.razones),
        }


class _Agotado(Exception):
    """Una hoja que no se pudo mandar a tiempo: la impresora siguió ocupada, detenida o sin responder, o se acabó el plazo del pedido.
    Nada de esa hoja llegó a la impresora."""

    def __init__(self, sin_conexion: bool, causa: str | None, *, por_plazo: int | None = None, estado: str | None = None,
                 razones=()):
        super().__init__(causa or "plazo")
        self.sin_conexion = sin_conexion   # la impresora no respondió (impresora_no_responde); si no, ocupada_agotada
        self.causa = causa                 # 'siguió detenida (media-empty-error) 60 s', 'no respondió a 3 consultas seguidas en 9 s'...
        self.por_plazo = por_plazo         # espera_max_s, si fue el plazo del pedido el que se acabó; con causa None, solo eso
        self.estado = None if sin_conexion else estado   # lo último que dijo la impresora: "ocupada", "detenida" o None
        self.razones = list(razones) if self.estado else []


@dataclass
class _Avance:
    reintentos: int = 0
    enviadas: int = 0                 # hojas que la impresora aceptó
    en_vuelo: bool = False            # un Print-Job salió y su respuesta no ha vuelto
    espera_impresora: float = 0.0     # segundos esperando a la impresora ocupada o detenida, antes de mandar
    estado_impresora: str | None = None   # lo último que dijo mientras se la esperaba: "ocupada", "detenida" o None (libre o no se sabe)
    razones: list[str] = field(default_factory=list)   # sus printer-state-reasons de ese momento, tal cual


@dataclass(eq=False)
class Documento:
    numero: int
    cfg: PrinterConfig
    spec: DocumentSpec
    llegada: float
    futuro: asyncio.Future
    origen: str
    plazo: float | None = None        # time.monotonic() hasta el que puede salir su primera hoja (espera_max_s); None: sin plazo
    preparacion: asyncio.Task | None = None
    etapa: str = "bajando"            # en qué va la preparación (_ETAPAS)
    paginas: int = 0                  # se sabe al leer el PDF
    cancelado: threading.Event = field(default_factory=threading.Event)  # corta una conversión que ya nadie espera
    vencimiento: asyncio.TimerHandle | None = None
    avance: _Avance | None = None


@dataclass
class Preparado:
    pdf: bytes
    paginas: int
    partes: list[bytes] | None = None   # ya convertido al formato fijo: un JPEG por hoja, o un PWG Raster con todo


# ── Opciones de printers.yml (colas_ipp) ────────────────────────────────────

def _avisar_una_vez(clave: str, texto: str) -> None:
    if clave not in _avisados:
        _avisados.add(clave)
        log.warning(texto)


def formato(cfg: PrinterConfig) -> str:
    f = str(cfg.ipp_format or "auto").strip()
    if f not in FORMATOS:
        _avisar_una_vez(f"fmt-{cfg.id}-{f}", f"printers.yml: ipp_format '{f}' de '{cfg.id}' no existe; se usa auto. Valen: {', '.join(FORMATOS)}")
        return "auto"
    return f


def tipo_pwg(cfg: PrinterConfig) -> str:
    t = str(cfg.ipp_pwg_type or "srgb_8").strip()
    if t not in pwg_raster.TIPOS:
        _avisar_una_vez(f"pwg-{cfg.id}-{t}", f"printers.yml: ipp_pwg_type '{t}' de '{cfg.id}' no existe; se usa srgb_8")
        return "srgb_8"
    return t


def _segundos(valor, defecto: float) -> float:
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return defecto
    return v if v >= 0 else defecto


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


# ── El plazo del pedido (espera_max_s) ──────────────────────────────────────

def _plazo_vigente(doc: Documento, avance: _Avance | None) -> float | None:
    """El plazo cuenta hasta que sale la primera hoja: después el documento sigue hasta el final."""
    if doc.plazo is None or (avance is not None and avance.enviadas > 0):
        return None
    return doc.plazo


def _limite(doc: Documento, avance: _Avance | None, maximo: float) -> tuple[float, bool]:
    """(segundos, es_el_plazo): cuánto se puede esperar algo antes de la primera hoja: maximo, o lo que le queda al plazo si es menos."""
    plazo = _plazo_vigente(doc, avance)
    if plazo is not None:
        queda = plazo - time.monotonic()
        if queda < maximo:
            return max(0.0, queda), True
    return maximo, False


def _revisar_plazo(doc: Documento, avance: _Avance) -> None:
    """Justo antes de mandar algo de un documento que todavía no saca ninguna hoja: si su plazo ya pasó, no se manda."""
    plazo = _plazo_vigente(doc, avance)
    if plazo is not None and time.monotonic() >= plazo:
        raise _Agotado(False, None, por_plazo=doc.spec.espera_max_s, estado=avance.estado_impresora, razones=avance.razones)


# ── Bajada y conversión (antes del turno) ───────────────────────────────────

async def _bajar_pdf(doc: Documento) -> bytes:
    async def bajar() -> httpx.Response:
        async with httpx.AsyncClient(timeout=BAJADA_TIMEOUT_S, follow_redirects=True) as client:
            r = await client.get(doc.spec.pdf_url)
            r.raise_for_status()
            return r

    try:
        r = await asyncio.wait_for(bajar(), BAJADA_MAX_S)
    except asyncio.TimeoutError as e:
        raise FallaDocumento("bajada_fallida", f"El PDF de {doc.origen} no terminó de bajar en {BAJADA_MAX_S:g} s") from e
    except httpx.HTTPStatusError as e:
        raise FallaDocumento("bajada_fallida", f"No se pudo bajar el PDF desde {doc.origen}: HTTP {e.response.status_code}") from e
    except Exception as e:  # httpx.HTTPError, InvalidURL, lo que sea: no se mandó nada a la impresora
        raise FallaDocumento("bajada_fallida", f"No se pudo bajar el PDF desde {doc.origen}: {type(e).__name__}") from e
    pdf = r.content
    if not pdf or pdf[:4] != b"%PDF":
        log.warning(f"IPP document {doc.cfg.id} doc {doc.numero}: {doc.origen} no devolvió un PDF "
                    f"(content-type {r.headers.get('content-type')}, {len(pdf)} bytes, primeros {pdf[:16]!r})")
        raise FallaDocumento("bajada_fallida", f"{doc.origen} no devolvió un PDF ({len(pdf)} bytes)")
    return pdf


def _contar_paginas(pdf: bytes) -> int:
    from pdf2image import pdfinfo_from_bytes

    n = int(pdfinfo_from_bytes(pdf, timeout=POPPLER_TIMEOUT_S).get("Pages", 0))
    if n < 1:
        raise ValueError("el PDF no trae páginas")
    return n


def _pdf_a_jpeg(pdf: bytes, paginas: int, cancelado: threading.Event | None = None) -> list[bytes]:
    """Cada página a JPEG como antes (200 dpi, calidad 92), una a la vez para que la memoria no crezca con el largo del PDF.
    Si cancelado queda marcado (la cola dejó de esperar este documento), se deja de convertir antes de la página siguiente."""
    from pdf2image import convert_from_bytes

    out = []
    for i in range(1, paginas + 1):
        if cancelado is not None and cancelado.is_set():
            raise pwg_raster.Cancelada(f"conversión cancelada antes de la página {i} de {paginas}")
        (img,) = convert_from_bytes(pdf, dpi=JPEG_DPI, first_page=i, last_page=i, timeout=POPPLER_TIMEOUT_S)
        buf = BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=92, optimize=True)
        out.append(buf.getvalue())
        del img
    return out


async def _pdf_a_ps(pdf: bytes) -> bytes:
    """PDF a PostScript con pdftops (poppler-utils), como antes."""
    proc = await asyncio.create_subprocess_exec(
        "pdftops", "-", "-", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(input=pdf), timeout=PS_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"pdftops failed: {err.decode('utf-8', errors='replace')[:200]}")
    return out


def _terminar_con_falla(doc: Documento, falla: FallaDocumento) -> None:
    if doc.futuro.done():
        return  # ya se respondió (por ejemplo, falló al bajar): no se registra dos veces
    if doc.vencimiento is not None:
        doc.vencimiento.cancel()
    log.warning(
        f"IPP document {doc.cfg.id} doc {doc.numero}: FALLA {falla.codigo}: {falla.mensaje} "
        f"(enviadas {falla.paginas_enviadas}/{falla.paginas_total}, hoja fallida {falla.pagina_fallida}, "
        f"resultado_desconocido={falla.resultado_desconocido}"
        + (f", impresora {falla.estado_impresora}" + (f": {', '.join(falla.razones)}" if falla.razones else "")
           if falla.estado_impresora else "")
        + ")"
    )
    doc.futuro.set_exception(falla)


def _cancelar_preparacion(doc: Documento) -> None:
    """Ya nadie espera la preparación: se corta la bajada y la conversión (en su hilo, antes de la página siguiente)."""
    doc.cancelado.set()
    if doc.preparacion is not None and not doc.preparacion.done():
        doc.preparacion.cancel()


async def _preparar(doc: Documento, conversiones: asyncio.Semaphore) -> Preparado | None:
    """Baja el PDF, cuenta sus páginas y, con formato fijo, lo convierte. Si falla, responde altiro y devuelve None."""
    try:
        t0 = time.monotonic()
        doc.etapa = "bajando"
        pdf = await _bajar_pdf(doc)
        t_bajada = time.monotonic() - t0
        doc.etapa = "leyendo"
        try:
            paginas = await asyncio.to_thread(_contar_paginas, pdf)
        except Exception as e:
            raise FallaDocumento("conversion_fallida", f"No se pudo leer el PDF: {type(e).__name__}") from e
        doc.paginas = paginas
        fmt = formato(doc.cfg)
        partes = None
        t1 = time.monotonic()
        if fmt != "auto":
            doc.etapa = "esperando_conversion"
            async with conversiones:
                doc.etapa = "convirtiendo"
                try:
                    if fmt == "image/jpeg":
                        partes = await asyncio.to_thread(_pdf_a_jpeg, pdf, paginas, doc.cancelado)
                    else:
                        partes = [await asyncio.to_thread(
                            pwg_raster.desde_pdf, pdf, paginas, tipo=tipo_pwg(doc.cfg), copias=doc.spec.copies,
                            timeout=POPPLER_TIMEOUT_S, cancelado=doc.cancelado)]
                except Exception as e:
                    raise FallaDocumento("conversion_fallida", f"No se pudo convertir el PDF a {fmt}: {type(e).__name__}",
                                         paginas_total=paginas) from e
        doc.etapa = "lista"
        log.info(
            f"IPP document {doc.cfg.id} doc {doc.numero}: PDF de {len(pdf)} bytes y {paginas} pág. bajado en {t_bajada:.2f} s"
            + (f", convertido a {fmt} en {time.monotonic() - t1:.2f} s ({sum(len(p) for p in partes)} bytes)" if partes else "")
        )
        return Preparado(pdf=pdf, paginas=paginas, partes=partes)
    except FallaDocumento as f:
        _terminar_con_falla(doc, f)
        return None
    except Exception as e:  # nada se mandó todavía a la impresora
        log.exception(f"IPP document {doc.cfg.id} doc {doc.numero}: error inesperado al preparar")
        _terminar_con_falla(doc, FallaDocumento("conversion_fallida", f"No se pudo preparar el PDF: {type(e).__name__}",
                                                paginas_total=doc.paginas))
        return None


# ── Envío a la impresora (con el turno) ─────────────────────────────────────

def _es_formato_no_soportado(e: Exception) -> bool:
    return isinstance(e, ipp_client.IPPError) and (
        e.status == ipp_client.STATUS_DOCUMENT_FORMAT_NOT_SUPPORTED or "format-not-supported" in str(e).lower()
    )


async def _esperar_impresora(doc: Documento, avance: _Avance, etiqueta: str) -> None:
    """Antes de cada Print-Job (contrato v2): consulta el estado (Get-Printer-Attributes) y espera, sin mandar nada, mientras la
    impresora imprime otra cosa (processing), está detenida (stopped: sin papel, atasco, tapa u otra razón) o contesta ocupada
    (0x0507), consultando cada CONSULTA_CADA_S, hasta espera_impresora_max_s o, mientras no haya salido ninguna hoja del documento,
    hasta su plazo: lo que llegue primero. Si se acaba lanza _Agotado. Desde la hoja 2, con copias, el tope sube SEG_POR_COPIA por
    cada copia de más: la impresora todavía imprime las copias de la hoja anterior (1-dic-2026).

    Esa espera larga es solo para una impresora que contesta. Antes de la primera hoja, a la CONSULTAS_SIN_RESPUESTA-ésima consulta
    seguida sin respuesta (no conecta o no contesta: apagada o sin red, unos 5 a 10 s) lanza _Agotado sin conexión
    (impresora_no_responde) sin haber mandado nada. Desde la hoja 2 la espera sigue hasta el tope: cortarla dejaría medio documento.

    espera_impresora_max_s 0: sin consulta, como antes. Una impresora que no sabe decir su estado (contesta un error a la consulta) se
    trata como antes: se manda sin esperar. Lo que dice queda en avance (estado_impresora y razones) para el detalle de una falla."""
    cfg = doc.cfg
    maximo = _segundos(cfg.espera_impresora_max_s, 60.0)
    if maximo <= 0:
        return
    if avance.enviadas > 0 and doc.spec.copies > 1:
        maximo += (doc.spec.copies - 1) * SEG_POR_COPIA
    inicio = time.monotonic()
    tope, es_plazo = _limite(doc, avance, maximo)
    fin = inicio + tope
    consultas = 0
    sin_respuesta = 0              # consultas seguidas sin respuesta
    racha_desde = inicio           # cuándo partió la primera de ellas
    while True:
        consultas += 1
        t_consulta = time.monotonic()
        try:
            e = await asyncio.wait_for(
                ipp_client.estado_impresora(cfg.device, timeout=CONSULTA_TIMEOUT_S, timeout_conexion=CONSULTA_CONEXION_S),
                max(0.5, min(CONSULTA_TIMEOUT_S + CONSULTA_CONEXION_S, fin - t_consulta)))
        except (ipp_client.IPPSinConexion, ipp_client.IPPResultadoDesconocido, asyncio.TimeoutError) as ex:
            if sin_respuesta == 0:
                racha_desde = t_consulta
            sin_respuesta += 1
            motivo = "sin responder"
            detalle = f"{type(ex).__name__}: {ex}" if str(ex) else type(ex).__name__
        except ipp_client.IPPOcupada as ex:
            sin_respuesta = 0
            motivo, detalle = "ocupada (0x0507)", str(ex)
            avance.estado_impresora, avance.razones = "ocupada", []
        except ipp_client.IPPError as ex:
            _avisar_una_vez(f"estado-{cfg.id}", f"IPP document {cfg.id}: la impresora no dice su estado ({ex}); se manda sin esperar")
            return
        else:
            if e["estado"] not in (ipp_client.PRINTER_STATE_PROCESSING, ipp_client.PRINTER_STATE_STOPPED):
                avance.estado_impresora, avance.razones = None, []
                break  # idle, o un estado que no dijo: se manda
            sin_respuesta = 0
            razones = ", ".join(e["razones"])
            if e["estado"] == ipp_client.PRINTER_STATE_PROCESSING:
                motivo = "ocupada imprimiendo" + (f" ({razones})" if razones else "")
                avance.estado_impresora = "ocupada"
            else:
                motivo = f"detenida ({razones or e['mensaje'] or 'sin razón'})"
                avance.estado_impresora = "detenida"
            avance.razones = list(e["razones"])
            detalle = e["mensaje"] or ""
        ahora = time.monotonic()
        if consultas == 1:
            log.info(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: la impresora está {motivo}"
                     + (f" [{detalle}]" if detalle else "")
                     + f"; se espera sin mandar nada hasta {tope:.0f} s" + (" (plazo del pedido)" if es_plazo else ""))
        if sin_respuesta >= CONSULTAS_SIN_RESPUESTA and avance.enviadas == 0:
            log.warning(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: la impresora no respondió a {sin_respuesta} consultas "
                        f"seguidas en {ahora - racha_desde:.1f} s [{detalle}]; apagada o sin red, no se manda")
            raise _Agotado(True, f"no respondió a {sin_respuesta} consultas seguidas en {ahora - racha_desde:.0f} s")
        if ahora >= fin:
            sin_conexion = sin_respuesta > 0
            log.warning(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: la impresora siguió {motivo} "
                        f"{ahora - inicio:.1f} s ({consultas} consultas); no se manda")
            causa = (f"no respondió en {ahora - inicio:.0f} s ({consultas} consultas)" if sin_conexion
                     else f"siguió {motivo} {ahora - inicio:.0f} s")
            raise _Agotado(sin_conexion, causa, por_plazo=doc.spec.espera_max_s if es_plazo else None,
                           estado=avance.estado_impresora, razones=avance.razones)
        if sin_respuesta:  # la siguiente parte CONSULTA_SIN_RESPUESTA_CADA_S después de que partió esta, o altiro si tardó más
            siguiente = t_consulta + CONSULTA_SIN_RESPUESTA_CADA_S
        else:
            siguiente = ahora + CONSULTA_CADA_S
        await asyncio.sleep(max(0.0, min(siguiente, fin) - time.monotonic()))
    if consultas > 1:
        esperado = time.monotonic() - inicio
        avance.espera_impresora += esperado
        log.info(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: la impresora quedó lista tras {esperado:.1f} s "
                 f"({consultas} consultas)")


async def _mandar(doc: Documento, avance: _Avance, datos: bytes, fmt: str, *, copies: int, job_name: str, etiqueta: str) -> dict:
    """Un Print-Job, cuando la impresora está lista. Lo repite solo si la impresora dijo ocupada o no abrió la conexión, hasta
    ipp_busy_retry_s (y, antes de la primera hoja, hasta el plazo del pedido). Lanza ipp_client.IPPError (rechazo),
    ipp_client.IPPResultadoDesconocido (salió y no contestó) o _Agotado (no salió)."""
    cfg = doc.cfg
    plazo_ocupada = _segundos(cfg.ipp_busy_retry_s, 45.0)
    timeout = _segundos(cfg.ipp_timeout_s, 120.0) or 120.0
    primer_fallo = None
    intento = 0
    while True:
        intento += 1
        await _esperar_impresora(doc, avance, etiqueta)
        _revisar_plazo(doc, avance)
        t0 = time.monotonic()
        avance.en_vuelo = True
        try:
            r = await ipp_client.enviar_trabajo(
                cfg.device, datos, document_format=fmt, copies=copies, requesting_user=doc.spec.requesting_user_name,
                job_name=job_name, timeout=timeout, timeout_conexion=TIMEOUT_CONEXION_S,
            )
        except (ipp_client.IPPOcupada, ipp_client.IPPSinConexion) as e:
            avance.en_vuelo = False  # no lo tomó: se sabe que no salió
            if primer_fallo is None:
                primer_fallo = t0
            transcurrido = time.monotonic() - primer_fallo
            espera = ESPERAS_S[min(intento - 1, len(ESPERAS_S) - 1)]
            sin_conexion = isinstance(e, ipp_client.IPPSinConexion)
            if not sin_conexion:
                avance.estado_impresora, avance.razones = "ocupada", []
            motivo = f"sin abrir la conexión ({e})" if sin_conexion else "ocupada (0x0507)"
            causa = (f"no abrió la conexión en {transcurrido:.0f} s ({intento} intentos)" if sin_conexion
                     else f"siguió ocupada (0x0507) {transcurrido:.0f} s ({intento} intentos)")
            plazo = _plazo_vigente(doc, avance)
            if plazo is not None and time.monotonic() + espera >= plazo:
                log.warning(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: impresora {motivo}, intento {intento}; "
                            f"se acaba el plazo del pedido ({doc.spec.espera_max_s} s)")
                raise _Agotado(sin_conexion, causa, por_plazo=doc.spec.espera_max_s, estado="ocupada") from e
            if transcurrido + espera > plazo_ocupada:
                log.warning(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: impresora {motivo}, intento {intento}; "
                            f"se acabó el plazo de {plazo_ocupada:g} s")
                raise _Agotado(sin_conexion, causa, estado="ocupada") from e
            avance.reintentos += 1
            log.warning(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: impresora {motivo}, intento {intento}; "
                        f"reintento en {espera:g} s")
            await asyncio.sleep(espera)
            continue
        except ipp_client.IPPError:
            avance.en_vuelo = False  # lo rechazó: no lo tomó
            raise
        avance.en_vuelo = False
        log.info(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: OK en {time.monotonic() - t0:.2f} s "
                 f"(intento {intento}, job-id {r.get('job_id')}, {len(datos)} bytes {fmt})")
        return r


def _falla(e: Exception, *, total: int, enviadas: int, hoja: int, que: str) -> FallaDocumento:
    """La falla del contrato para la excepción de una hoja. que: 'la hoja 2 de 3' o 'el documento (3 pág.)'."""
    salieron = f"; la impresora ya había aceptado {enviadas} de {total}" if enviadas else ""
    estado, razones = None, ()
    if isinstance(e, _Agotado):
        codigo = "impresora_no_responde" if e.sin_conexion else "ocupada_agotada"
        if e.causa is None:
            mensaje = f"No alcanzó a salir dentro de su plazo de {e.por_plazo} s y no se mandó {que}"
        elif e.por_plazo is not None:
            mensaje = f"No alcanzó a salir dentro de su plazo de {e.por_plazo} s: la impresora {e.causa} y no recibió {que}"
        else:
            mensaje = f"La impresora {e.causa} y no recibió {que}{salieron}"
        desconocido = enviadas > 0
        if codigo == "ocupada_agotada":
            estado, razones = e.estado, e.razones
    elif isinstance(e, ipp_client.IPPResultadoDesconocido):
        codigo = "sin_respuesta"
        mensaje = f"La impresora recibió {que} y no contestó ({e}); puede haber salido{salieron}"
        desconocido = True
    elif isinstance(e, ipp_client.IPPError):
        codigo = "pagina_fallida"
        mensaje = f"La impresora rechazó {que}: {e}{salieron}"
        desconocido = enviadas > 0
    else:
        codigo = "sin_respuesta"
        mensaje = f"Error al mandar {que}: {type(e).__name__}; puede haber salido{salieron}"
        desconocido = True
    return FallaDocumento(codigo, mensaje, paginas_total=total, paginas_enviadas=enviadas, pagina_fallida=hoja,
                          resultado_desconocido=desconocido, estado_impresora=estado, razones=razones)


async def _hojas(doc: Documento, avance: _Avance, partes: list[bytes], fmt: str) -> dict:
    """Una hoja por trabajo, en orden. Si una falla, las que siguen no se mandan."""
    total = len(partes)
    r: dict = {}
    for i, datos in enumerate(partes, start=1):
        try:
            r = await _mandar(doc, avance, datos, fmt, copies=doc.spec.copies, job_name=f"dashboard-{doc.cfg.id}-p{i}",
                              etiqueta=f"hoja {i}/{total}")
        except Exception as e:
            raise _falla(e, total=total, enviadas=i - 1, hoja=i, que=f"la hoja {i} de {total}") from e
        avance.enviadas = i
    return {**_publico(r), "format": fmt, "converted_from": "application/pdf", "pages": total}


async def _documento_entero(doc: Documento, avance: _Avance, datos: bytes, fmt: str, copies: int, paginas: int) -> dict:
    """El documento entero en un solo trabajo (PDF, PostScript o PWG Raster)."""
    try:
        r = await _mandar(doc, avance, datos, fmt, copies=copies, job_name=f"dashboard-{doc.cfg.id}",
                          etiqueta=f"documento ({paginas} pág., {fmt})")
    except Exception as e:
        if _es_formato_no_soportado(e):
            raise
        raise _falla(e, total=paginas, enviadas=0, hoja=1, que=f"el documento ({paginas} pág.)") from e
    avance.enviadas = paginas
    return _publico(r)


def _publico(r: dict) -> dict:
    """Lo que la respuesta de /document traía antes (sin job_id ni segundos, que van al registro)."""
    return {k: r[k] for k in ("status", "ipp_status", "ipp_reason", "bytes", "copies") if k in r}


async def _jpeg_en_el_turno(doc: Documento, avance: _Avance, prep: Preparado) -> list[bytes]:
    """La cascada llegó a JPEG: convierte en el turno, con el mismo tope que la preparación (y el plazo del pedido, si queda menos)."""
    limite, es_plazo = _limite(doc, avance, PREPARACION_MAX_S)
    try:
        return await asyncio.wait_for(asyncio.to_thread(_pdf_a_jpeg, prep.pdf, prep.paginas, doc.cancelado), limite)
    except asyncio.TimeoutError as e:
        doc.cancelado.set()
        if es_plazo:
            raise FallaDocumento("ocupada_agotada", f"No alcanzó a salir dentro de su plazo de {doc.spec.espera_max_s} s: "
                                 "el PDF se estaba convirtiendo a JPEG", paginas_total=prep.paginas, pagina_fallida=1) from e
        raise FallaDocumento("conversion_fallida", f"El PDF no terminó de convertirse a JPEG en {PREPARACION_MAX_S:g} s",
                             paginas_total=prep.paginas) from e
    except Exception as e:
        raise FallaDocumento("conversion_fallida", f"No se pudo convertir el PDF a JPEG: {type(e).__name__}",
                             paginas_total=prep.paginas) from e


async def _enviar(doc: Documento, prep: Preparado, avance: _Avance) -> dict:
    fmt = formato(doc.cfg)
    spec = doc.spec
    if fmt == "image/jpeg":
        return await _hojas(doc, avance, prep.partes or [], "image/jpeg")
    if fmt == "image/pwg-raster":
        try:
            r = await _documento_entero(doc, avance, prep.partes[0], "image/pwg-raster", 1, prep.paginas)
        except FallaDocumento:
            raise
        except Exception as e:  # un rechazo de formato acá es una falla más
            raise _falla(e, total=prep.paginas, enviadas=0, hoja=1, que=f"el documento ({prep.paginas} pág.)") from e
        return {**r, "copies": spec.copies, "format": "image/pwg-raster", "converted_from": "application/pdf",
                "pages": prep.paginas}

    # auto: la cascada de siempre, PDF → PostScript → JPEG (un trabajo por hoja)
    try:
        r = await _documento_entero(doc, avance, prep.pdf, spec.document_format, spec.copies, prep.paginas)
        return {**r, "format": spec.document_format}
    except ipp_client.IPPError as e:
        if not _es_formato_no_soportado(e):
            raise
    log.info(f"IPP document {doc.cfg.id} doc {doc.numero}: impresora rechazó PDF, intentando PostScript...")
    try:
        ps = await _pdf_a_ps(prep.pdf)
    except Exception as e:
        log.warning(f"PDF→PS falló: {type(e).__name__}: {e}, salto a JPEG")
        ps = None
    if ps is not None:
        try:
            r = await _documento_entero(doc, avance, ps, "application/postscript", spec.copies, prep.paginas)
            return {**r, "format": "application/postscript", "converted_from": "application/pdf"}
        except ipp_client.IPPError as e:
            if not _es_formato_no_soportado(e):
                raise
    log.info(f"IPP document {doc.cfg.id} doc {doc.numero}: impresora rechazó PostScript, convirtiendo a JPEG por página...")
    jpegs = await _jpeg_en_el_turno(doc, avance, prep)
    return await _hojas(doc, avance, jpegs, "image/jpeg")


# ── La cola ─────────────────────────────────────────────────────────────────

class ColaImpresora:
    """La cola de una impresora: un trabajador que atiende los documentos de a uno, en orden de llegada."""

    def __init__(self, printer_id: str):
        self.printer_id = printer_id
        self._pendientes: deque[Documento] = deque()
        self._hay = asyncio.Event()
        self._trabajador: asyncio.Task | None = None
        self.en_curso: Documento | None = None
        self._numero = 0

    def esperando(self) -> int:
        return sum(1 for d in self._pendientes if not d.futuro.done())

    def ocupada(self) -> bool:
        return self.en_curso is not None or self.esperando() > 0

    def encolar(self, cfg: PrinterConfig, spec: DocumentSpec, conversiones: asyncio.Semaphore) -> Documento:
        """Sin await: el orden de la cola es el orden en que llegan las peticiones."""
        if self._trabajador is None or self._trabajador.done():
            if self._trabajador is not None and not self._trabajador.cancelled() and self._trabajador.exception():
                log.error(f"cola {self.printer_id}: el trabajador se cayó ({self._trabajador.exception()!r}); se levanta otro")
            self._trabajador = asyncio.create_task(self._trabajar(), name=f"cola-{self.printer_id}")
        self._numero += 1
        loop = asyncio.get_running_loop()
        futuro = loop.create_future()
        # Si quien pidió ya colgó nadie lee el resultado: se lee aquí para que asyncio no lo reclame en el registro.
        futuro.add_done_callback(lambda f: f.cancelled() or f.exception())
        llegada = time.monotonic()
        doc = Documento(numero=self._numero, cfg=cfg, spec=spec, llegada=llegada, futuro=futuro, origen=_host(spec.pdf_url),
                        plazo=None if spec.espera_max_s is None else llegada + spec.espera_max_s)
        delante = self.esperando() + (1 if self.en_curso is not None else 0)
        log.info(f"IPP document → {cfg.id} doc {doc.numero} desde {doc.origen}, copias {spec.copies}, formato {formato(cfg)}"
                 + (f", plazo {spec.espera_max_s} s" if spec.espera_max_s is not None else "") + f"; delante en la cola: {delante}")
        doc.preparacion = asyncio.create_task(_preparar(doc, conversiones), name=f"preparar-{cfg.id}-{doc.numero}")
        if spec.espera_max_s is not None:
            doc.vencimiento = loop.call_later(spec.espera_max_s, self._vencer_en_cola, doc)
        self._pendientes.append(doc)
        self._hay.set()
        return doc

    def _vencer_en_cola(self, doc: Documento) -> None:
        """Se acabó el plazo del pedido mientras esperaba su turno: sale de la cola sin mandar nada y responde en ese momento.
        Al documento que ya tomó el trabajador no lo toca: ahí el plazo lo revisa el trabajador, antes de mandar cada cosa."""
        if doc.futuro.done() or doc not in self._pendientes:
            return
        self._pendientes.remove(doc)
        _cancelar_preparacion(doc)
        en_curso = self.en_curso
        # La impresora estaba ocupada con el documento de adelante, salvo que se sepa detenida (sin papel, atasco, tapa): entonces
        # es eso lo que tiene parada la cola.
        av = en_curso.avance if en_curso is not None else None
        if av is not None and av.estado_impresora == "detenida":
            estado, razones = "detenida", av.razones
        elif en_curso is not None:
            estado, razones = "ocupada", (av.razones if av is not None and av.estado_impresora == "ocupada" else [])
        else:
            estado, razones = None, []
        _terminar_con_falla(doc, FallaDocumento(
            "ocupada_agotada",
            f"No alcanzó a salir dentro de su plazo de {doc.spec.espera_max_s} s: esperaba su turno en la cola"
            + (f" detrás del documento {en_curso.numero}" if en_curso is not None else "")
            + (" (la impresora está detenida" + (f": {', '.join(razones)}" if razones else "") + ")"
               if estado == "detenida" else ""),
            paginas_total=doc.paginas, pagina_fallida=1 if doc.paginas else None, estado_impresora=estado, razones=razones))

    async def _trabajar(self) -> None:
        while True:
            if not self._pendientes:
                self._hay.clear()
                await self._hay.wait()
                continue
            doc = self._pendientes.popleft()
            if doc.vencimiento is not None:
                doc.vencimiento.cancel()  # desde aquí, el plazo lo revisa el trabajador
            if doc.futuro.done():
                continue  # ya respondido (falló al bajar o convertir): no ocupa la impresora
            try:
                self.en_curso = doc
                await self._atender(doc)
            except asyncio.CancelledError:
                av = doc.avance
                _cancelar_preparacion(doc)
                if av is not None and (av.enviadas > 0 or av.en_vuelo):
                    falla = FallaDocumento(
                        "sin_respuesta", "El servicio se detuvo con el documento en curso; puede haber salido en parte",
                        paginas_total=doc.paginas, paginas_enviadas=av.enviadas, pagina_fallida=av.enviadas + 1,
                        resultado_desconocido=True)
                else:  # 1-dic-2026: código propio; antes decía impresora_no_responde, como si la Brother no contestara
                    falla = FallaDocumento("servicio_detenido",
                                           "El servicio se detuvo antes de mandar el documento a la impresora",
                                           paginas_total=doc.paginas)
                _terminar_con_falla(doc, falla)
                raise
            except Exception as e:
                log.exception(f"IPP document {self.printer_id} doc {doc.numero}: error inesperado")
                av = doc.avance
                if av is not None and (av.enviadas > 0 or av.en_vuelo):
                    falla = FallaDocumento("sin_respuesta", f"Error interno al imprimir: {type(e).__name__}; puede haber salido",
                                           paginas_total=doc.paginas, paginas_enviadas=av.enviadas,
                                           pagina_fallida=av.enviadas + 1, resultado_desconocido=True)
                else:
                    falla = FallaDocumento("conversion_fallida", f"Error interno antes de mandar el documento: {type(e).__name__}",
                                           paginas_total=doc.paginas)
                _terminar_con_falla(doc, falla)
            finally:
                self.en_curso = None

    async def _atender(self, doc: Documento) -> None:
        turno = time.monotonic()
        espera = turno - doc.llegada
        avance = doc.avance = _Avance()
        limite, es_plazo = _limite(doc, avance, PREPARACION_MAX_S)
        try:
            prep = await asyncio.wait_for(asyncio.shield(doc.preparacion), limite)
        except asyncio.TimeoutError:
            # La preparación no alcanzó: no se manda nada y la cola sigue con el siguiente.
            etapa = doc.etapa
            _cancelar_preparacion(doc)
            if es_plazo:
                falla = FallaDocumento("ocupada_agotada",
                                       f"No alcanzó a salir dentro de su plazo de {doc.spec.espera_max_s} s: {_ETAPAS.get(etapa, etapa)}",
                                       paginas_total=doc.paginas, pagina_fallida=1 if doc.paginas else None)
            elif etapa == "bajando":
                falla = FallaDocumento("bajada_fallida",
                                       f"El PDF de {doc.origen} no terminó de bajar en {limite:g} s desde su turno")
            else:
                falla = FallaDocumento("conversion_fallida",
                                       f"El PDF no terminó de prepararse en {limite:g} s desde su turno ({_ETAPAS.get(etapa, etapa)})",
                                       paginas_total=doc.paginas)
            _terminar_con_falla(doc, falla)
            return
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            prep = None  # se canceló solo la preparación
        if prep is None or doc.futuro.done():
            if not doc.futuro.done():
                _terminar_con_falla(doc, FallaDocumento("conversion_fallida", "La preparación del PDF se canceló",
                                                        paginas_total=doc.paginas))
            return  # falló al bajar o convertir: ya se respondió y no ocupa la impresora
        log.info(f"IPP document {doc.cfg.id} doc {doc.numero}: turno tras {espera:.1f} s en cola "
                 f"({prep.paginas} pág., formato {formato(doc.cfg)})")
        try:
            r = await _enviar(doc, prep, avance)
        except FallaDocumento as f:
            _terminar_con_falla(doc, f)
            return
        except Exception as e:  # una falla de envío que no pasó por _falla (no debería): se informa sin repetir nada
            _terminar_con_falla(doc, _falla(e, total=prep.paginas, enviadas=avance.enviadas, hoja=avance.enviadas + 1,
                                            que=f"la hoja {avance.enviadas + 1} de {prep.paginas}"))
            return
        r["espera_cola_s"] = round(espera, 2)
        r["espera_impresora_s"] = round(avance.espera_impresora, 2)
        r["reintentos"] = avance.reintentos
        log.info(f"IPP document {doc.cfg.id} doc {doc.numero}: listo, {r.get('pages', prep.paginas)} pág. aceptadas en "
                 f"{time.monotonic() - turno:.1f} s ({espera:.1f} s en cola, {avance.espera_impresora:.1f} s esperando a la "
                 f"impresora, {avance.reintentos} reintentos)")
        if not doc.futuro.done():
            doc.futuro.set_result(r)

    def detener(self) -> asyncio.Task | None:
        """Al apagar: corta al trabajador y responde a lo que seguía en la cola (eso no se mandó: servicio_detenido, con
        resultado_desconocido false). Devuelve el trabajador cortado."""
        trabajador = None
        if self._trabajador is not None and not self._trabajador.done():
            self._trabajador.cancel()
            trabajador = self._trabajador
        while self._pendientes:
            doc = self._pendientes.popleft()
            _cancelar_preparacion(doc)
            _terminar_con_falla(doc, FallaDocumento(
                "servicio_detenido", "El servicio se detuvo antes de mandar el documento a la impresora",
                paginas_total=doc.paginas))
        return trabajador


class ColasIPP:
    """Las colas de todas las impresoras IPP del servicio (una por printer_id)."""

    def __init__(self):
        self._colas: dict[str, ColaImpresora] = {}
        self._conversiones: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _al_dia(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:  # primera vez, o (solo en pruebas) otro event loop
            self._loop = loop
            self._colas = {}
            self._conversiones = asyncio.Semaphore(1)  # una conversión a la vez: la Pi no se queda sin memoria

    def cola(self, printer_id: str) -> ColaImpresora:
        self._al_dia()
        if printer_id not in self._colas:
            self._colas[printer_id] = ColaImpresora(printer_id)
        return self._colas[printer_id]

    async def imprimir(self, cfg: PrinterConfig, spec: DocumentSpec) -> dict:
        """Encola el documento y espera su resultado. Si quien pidió cuelga, el documento sigue y sale igual."""
        cola = self.cola(cfg.id)
        doc = cola.encolar(cfg, spec, self._conversiones)
        try:
            return await asyncio.shield(doc.futuro)
        except asyncio.CancelledError:
            log.info(f"IPP document {cfg.id} doc {doc.numero}: quien lo pidió colgó; el documento sigue en la cola y sale igual")
            raise

    def estado(self) -> dict:
        return {pid: {"en_curso": c.en_curso is not None, "esperando": c.esperando()} for pid, c in self._colas.items()}

    def ocupadas(self) -> bool:
        return any(c.ocupada() for c in self._colas.values())

    async def drenar(self, max_s: float) -> None:
        """Al apagar: espera hasta max_s que las colas terminen lo que tienen y después detiene a los trabajadores."""
        if self._loop is not None and self._loop is not asyncio.get_running_loop():
            return
        fin = time.monotonic() + max_s
        if self.ocupadas():
            log.info(f"apagando: se espera hasta {max_s:.0f} s que las colas de /document terminen ({self.estado()})")
        while self.ocupadas() and time.monotonic() < fin:
            await asyncio.sleep(0.2)
        if self.ocupadas():
            log.warning(f"apagando: quedaron documentos sin terminar tras {max_s:.0f} s: {self.estado()}")
        cortados = [t for t in (c.detener() for c in self._colas.values()) if t is not None]
        if cortados:
            await asyncio.wait(cortados, timeout=2.0)
