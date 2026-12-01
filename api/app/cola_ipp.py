"""Cola de POST /document por impresora IPP (1-dic-2026).

Medido en la Pi el 1-dic-2026: /document mandaba las hojas de un PDF apenas llegaba la petición, cada una como un Print-Job aparte
y sin cola ni candado, así que dos documentos a la vez salían con las hojas intercaladas. Una hoja que fallaba cortaba las que
seguían, sin reintento, y la respuesta era un 502 que Cloudflare tapa. Desde ahora:

- Una cola por impresora, en orden de llegada, un documento a la vez. Nunca rechaza por estar ocupada: el documento espera su turno.
- Lo manda el trabajador de la cola, una tarea aparte de la petición: si quien pidió cuelga (Cloudflare corta a los 100 s), el
  documento sale igual, completo. El turno se suelta recién cuando la impresora aceptó la última hoja, o cuando el documento falló.
- El PDF se baja (y, con formato fijo, se convierte) apenas llega la petición, mientras espera su turno: un enlace firmado no vence
  en la cola, y una bajada que falla responde altiro, sin esperar turno ni ocupar la impresora.
- Una hoja se repite solo si la impresora contesta server-error-busy (0x0507) o no abre la conexión (no se mandó nada), con esperas
  crecientes hasta ipp_busy_retry_s (45 s). Lo que la impresora pudo haber aceptado no se repite: nunca hay hojas dobles.
- Las fallas responden 503 con detail = FallaDocumento.detalle() (codigo, paginas_total, paginas_enviadas, pagina_fallida,
  resultado_desconocido, mensaje). El éxito, 200 como antes, más espera_cola_s y reintentos.

La cola vive en memoria, en el único proceso de uvicorn (como siempre: nunca correr con varios workers). Al apagar, main.py espera
que se vacíe (drenar), y docker-compose le da el tiempo (stop_grace_period).
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time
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
BAJADA_TIMEOUT_S = 15.0    # bajar el PDF, como antes
JPEG_DPI = 200             # como antes
PS_TIMEOUT_S = 30.0

_avisados: set[str] = set()


class FallaDocumento(Exception):
    """Un documento que no salió completo. detalle() es el cuerpo del 503 (contrato con el dashboard, 1-dic-2026)."""

    def __init__(self, codigo: str, mensaje: str, *, paginas_total: int = 0, paginas_enviadas: int = 0,
                 pagina_fallida: int | None = None, resultado_desconocido: bool = False):
        super().__init__(mensaje)
        self.codigo = codigo
        self.mensaje = mensaje
        self.paginas_total = paginas_total
        self.paginas_enviadas = paginas_enviadas
        self.pagina_fallida = pagina_fallida
        self.resultado_desconocido = resultado_desconocido

    def detalle(self) -> dict:
        return {
            "codigo": self.codigo,
            "paginas_total": self.paginas_total,
            "paginas_enviadas": self.paginas_enviadas,
            "pagina_fallida": self.pagina_fallida,
            "resultado_desconocido": self.resultado_desconocido,
            "mensaje": self.mensaje,
        }


class _Agotado(Exception):
    """Una hoja que siguió ocupada o sin conexión hasta que se acabó su plazo de reintentos."""

    def __init__(self, ultimo: Exception, intentos: int, segundos: float):
        super().__init__(str(ultimo))
        self.ultimo = ultimo
        self.intentos = intentos
        self.segundos = segundos


@dataclass(eq=False)
class Documento:
    numero: int
    cfg: PrinterConfig
    spec: DocumentSpec
    llegada: float
    futuro: asyncio.Future
    origen: str
    preparacion: asyncio.Task | None = None


@dataclass
class Preparado:
    pdf: bytes
    paginas: int
    partes: list[bytes] | None = None   # ya convertido al formato fijo: un JPEG por hoja, o un PWG Raster con todo


@dataclass
class _Avance:
    reintentos: int = 0
    enviadas: int = 0
    ultimo: dict = field(default_factory=dict)


# ── Opciones de printers.yml ────────────────────────────────────────────────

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


# ── Bajada y conversión (antes del turno) ───────────────────────────────────

async def _bajar_pdf(doc: Documento) -> bytes:
    try:
        async with httpx.AsyncClient(timeout=BAJADA_TIMEOUT_S, follow_redirects=True) as client:
            r = await client.get(doc.spec.pdf_url)
            r.raise_for_status()
            pdf = r.content
    except httpx.HTTPStatusError as e:
        raise FallaDocumento("bajada_fallida", f"No se pudo bajar el PDF desde {doc.origen}: HTTP {e.response.status_code}") from e
    except Exception as e:  # httpx.HTTPError, InvalidURL, lo que sea: no se mandó nada a la impresora
        raise FallaDocumento("bajada_fallida", f"No se pudo bajar el PDF desde {doc.origen}: {type(e).__name__}") from e
    if not pdf or pdf[:4] != b"%PDF":
        log.warning(f"IPP document {doc.cfg.id} doc {doc.numero}: {doc.origen} no devolvió un PDF "
                    f"(content-type {r.headers.get('content-type')}, {len(pdf)} bytes, primeros {pdf[:16]!r})")
        raise FallaDocumento("bajada_fallida", f"{doc.origen} no devolvió un PDF ({len(pdf)} bytes)")
    return pdf


def _contar_paginas(pdf: bytes) -> int:
    from pdf2image import pdfinfo_from_bytes

    n = int(pdfinfo_from_bytes(pdf).get("Pages", 0))
    if n < 1:
        raise ValueError("el PDF no trae páginas")
    return n


def _pdf_a_jpeg(pdf: bytes, paginas: int) -> list[bytes]:
    """Cada página a JPEG como antes (200 dpi, calidad 92), una a la vez para que la memoria no crezca con el largo del PDF."""
    from pdf2image import convert_from_bytes

    out = []
    for i in range(1, paginas + 1):
        (img,) = convert_from_bytes(pdf, dpi=JPEG_DPI, first_page=i, last_page=i)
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
    log.warning(
        f"IPP document {doc.cfg.id} doc {doc.numero}: FALLA {falla.codigo}: {falla.mensaje} "
        f"(enviadas {falla.paginas_enviadas}/{falla.paginas_total}, hoja fallida {falla.pagina_fallida}, "
        f"resultado_desconocido={falla.resultado_desconocido})"
    )
    doc.futuro.set_exception(falla)


async def _preparar(doc: Documento, conversiones: asyncio.Semaphore) -> Preparado | None:
    """Baja el PDF, cuenta sus páginas y, con formato fijo, lo convierte. Si falla, responde altiro y devuelve None."""
    try:
        t0 = time.monotonic()
        pdf = await _bajar_pdf(doc)
        t_bajada = time.monotonic() - t0
        try:
            paginas = await asyncio.to_thread(_contar_paginas, pdf)
        except Exception as e:
            raise FallaDocumento("conversion_fallida", f"No se pudo leer el PDF: {type(e).__name__}") from e
        fmt = formato(doc.cfg)
        partes = None
        t1 = time.monotonic()
        if fmt != "auto":
            async with conversiones:
                try:
                    if fmt == "image/jpeg":
                        partes = await asyncio.to_thread(_pdf_a_jpeg, pdf, paginas)
                    else:
                        partes = [await asyncio.to_thread(
                            pwg_raster.desde_pdf, pdf, paginas, tipo=tipo_pwg(doc.cfg), copias=doc.spec.copies)]
                except Exception as e:
                    raise FallaDocumento("conversion_fallida", f"No se pudo convertir el PDF a {fmt}: {type(e).__name__}",
                                         paginas_total=paginas) from e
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
        _terminar_con_falla(doc, FallaDocumento("conversion_fallida", f"No se pudo preparar el PDF: {type(e).__name__}"))
        return None


# ── Envío a la impresora (con el turno) ─────────────────────────────────────

def _es_formato_no_soportado(e: Exception) -> bool:
    return isinstance(e, ipp_client.IPPError) and (
        e.status == ipp_client.STATUS_DOCUMENT_FORMAT_NOT_SUPPORTED or "format-not-supported" in str(e).lower()
    )


async def _mandar(doc: Documento, avance: _Avance, datos: bytes, fmt: str, *, copies: int, job_name: str, etiqueta: str) -> dict:
    """Un Print-Job. Lo repite solo si la impresora dijo ocupada o no abrió la conexión, hasta ipp_busy_retry_s.
    Lanza ipp_client.IPPError (rechazo), ipp_client.IPPResultadoDesconocido o _Agotado."""
    cfg = doc.cfg
    plazo = _segundos(cfg.ipp_busy_retry_s, 45.0)
    timeout = _segundos(cfg.ipp_timeout_s, 120.0) or 120.0
    primer_fallo = None
    intento = 0
    while True:
        intento += 1
        t0 = time.monotonic()
        try:
            r = await ipp_client.enviar_trabajo(
                cfg.device, datos, document_format=fmt, copies=copies, requesting_user=doc.spec.requesting_user_name,
                job_name=job_name, timeout=timeout, timeout_conexion=TIMEOUT_CONEXION_S,
            )
        except (ipp_client.IPPOcupada, ipp_client.IPPSinConexion) as e:
            if primer_fallo is None:
                primer_fallo = t0
            transcurrido = time.monotonic() - primer_fallo
            espera = ESPERAS_S[min(intento - 1, len(ESPERAS_S) - 1)]
            motivo = "impresora ocupada (0x0507)" if isinstance(e, ipp_client.IPPOcupada) else f"sin conexión con la impresora ({e})"
            if transcurrido + espera > plazo:
                log.warning(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: {motivo}, intento {intento}; "
                            f"se acabó el plazo de {plazo:g} s")
                raise _Agotado(e, intento, transcurrido) from e
            avance.reintentos += 1
            log.warning(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: {motivo}, intento {intento}; "
                        f"reintento en {espera:g} s")
            await asyncio.sleep(espera)
            continue
        log.info(f"IPP document {cfg.id} doc {doc.numero}: {etiqueta}: OK en {time.monotonic() - t0:.2f} s "
                 f"(intento {intento}, job-id {r.get('job_id')}, {len(datos)} bytes {fmt})")
        return r


def _falla(e: Exception, *, total: int, enviadas: int, hoja: int, que: str) -> FallaDocumento:
    """La falla del contrato para la excepción de una hoja. que: 'la hoja 2 de 3' o 'el documento (3 hojas)'."""
    salieron = f"; la impresora ya había aceptado {enviadas} de {total}" if enviadas else ""
    if isinstance(e, _Agotado):
        if isinstance(e.ultimo, ipp_client.IPPOcupada):
            codigo = "ocupada_agotada"
            mensaje = f"La impresora siguió ocupada {e.segundos:.0f} s ({e.intentos} intentos) y no recibió {que}{salieron}"
        else:
            codigo = "impresora_no_responde"
            mensaje = f"La impresora no abrió la conexión en {e.segundos:.0f} s ({e.intentos} intentos) y no recibió {que}{salieron}"
        desconocido = enviadas > 0
    elif isinstance(e, ipp_client.IPPResultadoDesconocido):
        codigo = "pagina_fallida"
        mensaje = f"Sin respuesta de la impresora a {que} ({e}); puede haber salido{salieron}"
        desconocido = True
    elif isinstance(e, ipp_client.IPPError):
        codigo = "pagina_fallida"
        mensaje = f"La impresora rechazó {que}: {e}{salieron}"
        desconocido = enviadas > 0
    else:
        codigo = "pagina_fallida"
        mensaje = f"Error al mandar {que}: {type(e).__name__}{salieron}"
        desconocido = True
    return FallaDocumento(codigo, mensaje, paginas_total=total, paginas_enviadas=enviadas, pagina_fallida=hoja,
                          resultado_desconocido=desconocido)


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
    try:
        jpegs = await asyncio.to_thread(_pdf_a_jpeg, prep.pdf, prep.paginas)
    except Exception as e:
        raise FallaDocumento("conversion_fallida", f"No se pudo convertir el PDF a JPEG: {type(e).__name__}",
                             paginas_total=prep.paginas) from e
    return await _hojas(doc, avance, jpegs, "image/jpeg")


# ── La cola ─────────────────────────────────────────────────────────────────

class ColaImpresora:
    """La cola de una impresora: un trabajador que atiende los documentos de a uno, en orden de llegada."""

    def __init__(self, printer_id: str):
        self.printer_id = printer_id
        self._pendientes: asyncio.Queue[Documento] = asyncio.Queue()
        self._trabajador: asyncio.Task | None = None
        self.en_curso: Documento | None = None
        self._numero = 0

    def esperando(self) -> int:
        return self._pendientes.qsize()

    def ocupada(self) -> bool:
        return self.en_curso is not None or self.esperando() > 0

    def encolar(self, cfg: PrinterConfig, spec: DocumentSpec, conversiones: asyncio.Semaphore) -> Documento:
        """Sin await: el orden de la cola es el orden en que llegan las peticiones."""
        if self._trabajador is None or self._trabajador.done():
            if self._trabajador is not None and not self._trabajador.cancelled() and self._trabajador.exception():
                log.error(f"cola {self.printer_id}: el trabajador se cayó ({self._trabajador.exception()!r}); se levanta otro")
            self._trabajador = asyncio.create_task(self._trabajar(), name=f"cola-{self.printer_id}")
        self._numero += 1
        futuro = asyncio.get_running_loop().create_future()
        # Si quien pidió ya colgó nadie lee el resultado: se lee aquí para que asyncio no lo reclame en el registro.
        futuro.add_done_callback(lambda f: f.cancelled() or f.exception())
        doc = Documento(numero=self._numero, cfg=cfg, spec=spec, llegada=time.monotonic(), futuro=futuro,
                        origen=_host(spec.pdf_url))
        delante = self.esperando() + (1 if self.en_curso is not None else 0)
        log.info(f"IPP document → {cfg.id} doc {doc.numero} desde {doc.origen}, copias {spec.copies}, "
                 f"formato {formato(cfg)}; delante en la cola: {delante}")
        doc.preparacion = asyncio.create_task(_preparar(doc, conversiones), name=f"preparar-{cfg.id}-{doc.numero}")
        self._pendientes.put_nowait(doc)
        return doc

    async def _trabajar(self) -> None:
        while True:
            doc = await self._pendientes.get()
            try:
                self.en_curso = doc
                await self._atender(doc)
            except asyncio.CancelledError:
                _terminar_con_falla(doc, FallaDocumento(
                    "pagina_fallida", "El servicio se detuvo con el documento en curso; puede haber salido en parte",
                    resultado_desconocido=True))
                raise
            except Exception as e:
                log.exception(f"IPP document {self.printer_id} doc {doc.numero}: error inesperado")
                _terminar_con_falla(doc, FallaDocumento(
                    "pagina_fallida", f"Error interno al imprimir: {type(e).__name__}", resultado_desconocido=True))
            finally:
                self.en_curso = None
                self._pendientes.task_done()

    async def _atender(self, doc: Documento) -> None:
        turno = time.monotonic()
        espera = turno - doc.llegada
        try:
            prep = await doc.preparacion
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            prep = None  # se canceló solo la preparación (al apagar): no se manda
        if prep is None or doc.futuro.done():
            return  # falló al bajar o convertir: ya se respondió y no ocupa la impresora
        log.info(f"IPP document {doc.cfg.id} doc {doc.numero}: turno tras {espera:.1f} s en cola "
                 f"({prep.paginas} pág., formato {formato(doc.cfg)})")
        avance = _Avance()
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
        r["reintentos"] = avance.reintentos
        log.info(f"IPP document {doc.cfg.id} doc {doc.numero}: listo, {r.get('pages', prep.paginas)} pág. aceptadas en "
                 f"{time.monotonic() - turno:.1f} s ({espera:.1f} s en cola, {avance.reintentos} reintentos)")
        if not doc.futuro.done():
            doc.futuro.set_result(r)

    def detener(self) -> None:
        """Al apagar: corta al trabajador y responde a lo que seguía en la cola (eso no se mandó)."""
        if self._trabajador is not None and not self._trabajador.done():
            self._trabajador.cancel()
        while not self._pendientes.empty():
            doc = self._pendientes.get_nowait()
            if doc.preparacion is not None and not doc.preparacion.done():
                doc.preparacion.cancel()
            _terminar_con_falla(doc, FallaDocumento(
                "impresora_no_responde", "El servicio se detuvo antes de mandar el documento a la impresora"))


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
            log.info(f"apagando: se espera que las colas de /document terminen ({self.estado()})")
        while self.ocupadas() and time.monotonic() < fin:
            await asyncio.sleep(0.2)
        if self.ocupadas():
            log.warning(f"apagando: quedaron documentos sin terminar tras {max_s:g} s: {self.estado()}")
        for c in self._colas.values():
            c.detener()
