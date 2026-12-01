"""
IPP (Internet Printing Protocol) client - implementación mínima.

Permite mandar PDFs a impresoras de red que soporten IPP nativo (la mayoría
de las modernas: Brother, EPSON, HP, Canon recientes). NO requiere CUPS ni
drivers — el protocolo IPP es HTTP + binary attributes.

Probado contra: Brother DCP-T720DW (192.168.1.42:631/ipp/print).

Referencias:
    RFC 8011 - Internet Printing Protocol/1.1: Model and Semantics
    RFC 2911 - Internet Printing Protocol/1.0: Model and Semantics
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time

import httpx

log = logging.getLogger(__name__)


# ── Constantes IPP (RFC 8011) ────────────────────────────────────────────────

IPP_VERSION = b"\x02\x00"  # IPP 2.0

# Operations (request)
OP_PRINT_JOB              = 0x0002
OP_GET_PRINTER_ATTRIBUTES = 0x000B

# Status codes (response)
STATUS_OK                       = 0x0000
STATUS_OK_IGNORED               = 0x0001
STATUS_OK_ATTRIBUTES_OR_VALUES  = 0x0002
STATUS_CLIENT_ERROR_BAD_REQUEST = 0x0400
STATUS_DOCUMENT_FORMAT_NOT_SUPPORTED = 0x040A
STATUS_SERVER_ERROR_BUSY        = 0x0507

# printer-state (RFC 8011 §5.4.11)
PRINTER_STATE_IDLE       = 3
PRINTER_STATE_PROCESSING = 4
PRINTER_STATE_STOPPED    = 5

# Delimiter tags
TAG_OPERATION_ATTRS = 0x01
TAG_JOB_ATTRS       = 0x02
TAG_END_ATTRS       = 0x03
TAG_PRINTER_ATTRS   = 0x04

# Value tags
TAG_INTEGER       = 0x21
TAG_BOOLEAN       = 0x22
TAG_ENUM          = 0x23
TAG_KEYWORD       = 0x44
TAG_NAME          = 0x42
TAG_TEXT          = 0x41
TAG_URI           = 0x45
TAG_CHARSET       = 0x47
TAG_LANGUAGE      = 0x48
TAG_MIMETYPE      = 0x49


# ── Builders ────────────────────────────────────────────────────────────────

def _attr(tag: int, name: bytes, value: bytes) -> bytes:
    """Construye un atributo IPP: tag + name-len + name + value-len + value."""
    return (
        bytes([tag])
        + struct.pack(">H", len(name)) + name
        + struct.pack(">H", len(value)) + value
    )


def _build_print_job_request(
    printer_uri: str,
    pdf_bytes: bytes,
    *,
    request_id: int = 1,
    copies: int = 1,
    document_format: str = "application/pdf",
    requesting_user: str = "anonymous",
    job_name: str = "dashboard-print",
) -> bytes:
    """Arma el request IPP Print-Job binario completo."""
    header = (
        IPP_VERSION
        + struct.pack(">H", OP_PRINT_JOB)
        + struct.pack(">I", request_id)
    )
    op_attrs = (
        bytes([TAG_OPERATION_ATTRS])
        + _attr(TAG_CHARSET,   b"attributes-charset",            b"utf-8")
        + _attr(TAG_LANGUAGE,  b"attributes-natural-language",   b"en")
        + _attr(TAG_URI,       b"printer-uri",                   printer_uri.encode("ascii"))
        + _attr(TAG_NAME,      b"requesting-user-name",          requesting_user.encode("utf-8"))
        + _attr(TAG_NAME,      b"job-name",                      job_name.encode("utf-8"))
        + _attr(TAG_MIMETYPE,  b"document-format",               document_format.encode("ascii"))
    )
    # sides one-sided en cada trabajo (1-dic-2026, regla de Pablo: «jamás debes imprimir en ambas caras, siempre 1 cara,
    # siempre, sino la impresora se atasca»). La Brother DCP-T720DW acepta doble cara y se atasca con ella: ese día una
    # prueba mandada en doble cara desde un Mac la dejó con media-jam. No depender de sides-default de la impresora.
    job_attrs = (
        bytes([TAG_JOB_ATTRS])
        + _attr(TAG_INTEGER,   b"copies",                        struct.pack(">i", copies))
        + _attr(TAG_KEYWORD,   b"sides",                         b"one-sided")
    )
    end = bytes([TAG_END_ATTRS])
    return header + op_attrs + job_attrs + end + pdf_bytes


# ── Parser de respuesta (mínimo, solo extrae status) ────────────────────────

def _parse_response_status(data: bytes) -> tuple[int, str]:
    """
    Devuelve (status_code, reason). El status code IPP está en bytes 2:4
    de la respuesta binaria. Si la respuesta no es IPP válida (ej. HTML
    de error), retorna -1.

    Tabla de códigos IPP (RFC 8011 §3.1.6):
      0x0000 - 0x00FF: successful (todo OK)
      0x0100 - 0x01FF: informational (redirect, etc.)
      0x0200 - 0x02FF: redirection
      0x0400 - 0x04FF: client-error (job rechazado)
      0x0500 - 0x05FF: server-error
    """
    if len(data) < 8:
        return -1, f"respuesta IPP truncada ({len(data)} bytes)"

    # Primer byte debería ser version-major (típicamente 0x01 o 0x02)
    if data[0] not in (0x01, 0x02):
        return -1, f"respuesta no parece IPP (byte 0=0x{data[0]:02X}, esperado 0x01/0x02)"

    status = struct.unpack(">H", data[2:4])[0]
    reason = _IPP_STATUS_NAMES.get(status, f"0x{status:04X}")
    return status, reason


# Nombres legibles de los status code IPP más comunes
_IPP_STATUS_NAMES = {
    0x0000: "successful-ok",
    0x0001: "successful-ok-ignored-or-substituted-attributes",
    0x0002: "successful-ok-conflicting-attributes",
    0x0400: "client-error-bad-request",
    0x0401: "client-error-forbidden",
    0x0402: "client-error-not-authenticated",
    0x0403: "client-error-not-authorized",
    0x0404: "client-error-not-possible",
    0x0405: "client-error-timeout",
    0x0406: "client-error-not-found",
    0x0407: "client-error-gone",
    0x0408: "client-error-request-entity-too-large",
    0x0409: "client-error-request-value-too-long",
    0x040A: "client-error-document-format-not-supported",
    0x040B: "client-error-attributes-or-values-not-supported",
    0x040C: "client-error-uri-scheme-not-supported",
    0x040D: "client-error-charset-not-supported",
    0x040E: "client-error-conflicting-attributes",
    0x040F: "client-error-compression-not-supported",
    0x0410: "client-error-compression-error",
    0x0411: "client-error-document-format-error",
    0x0412: "client-error-document-access-error",
    0x0500: "server-error-internal-error",
    0x0501: "server-error-operation-not-supported",
    0x0502: "server-error-service-unavailable",
    0x0503: "server-error-version-not-supported",
    0x0504: "server-error-device-error",
    0x0505: "server-error-temporary-error",
    0x0506: "server-error-not-accepting-jobs",
    0x0507: "server-error-busy",
    0x0508: "server-error-job-canceled",
    0x0509: "server-error-multiple-document-jobs-not-supported",
}


def _leer_atributos(data: bytes) -> dict[str, list]:
    """Los atributos de una respuesta IPP: nombre → valores (int para integer y enum, bool, texto para keyword, name, text, uri y
    parecidos; lo demás se salta). Un valor sin nombre es otro valor del atributo anterior. Nunca lanza: lo que no se entiende se corta."""
    out: dict[str, list] = {}
    try:
        i, nombre = 8, None
        while i < len(data):
            tag = data[i]
            i += 1
            if tag == TAG_END_ATTRS:
                break
            if tag < 0x10:  # comienzo de un grupo
                continue
            nlen = struct.unpack(">H", data[i:i + 2])[0]
            i += 2
            if nlen:  # sin nombre: otro valor del atributo anterior
                nombre = data[i:i + nlen].decode("utf-8", "replace")
            i += nlen
            vlen = struct.unpack(">H", data[i:i + 2])[0]
            i += 2
            valor = data[i:i + vlen]
            if len(valor) != vlen:
                break
            i += vlen
            if nombre is None:
                continue
            if tag in (TAG_INTEGER, TAG_ENUM) and vlen == 4:
                out.setdefault(nombre, []).append(struct.unpack(">i", valor)[0])
            elif tag == TAG_BOOLEAN and vlen == 1:
                out.setdefault(nombre, []).append(bool(valor[0]))
            elif 0x41 <= tag <= 0x49:
                out.setdefault(nombre, []).append(valor.decode("utf-8", "replace"))
    except (struct.error, IndexError):
        pass
    return out


def _parse_job_attributes(data: bytes) -> dict:
    """job-id, job-state y job-state-reasons de la respuesta a un Print-Job, lo que venga. Solo para el registro: nunca lanza."""
    attrs = _leer_atributos(data)
    out: dict = {}
    for nombre in ("job-id", "job-state"):
        enteros = [v for v in attrs.get(nombre, []) if type(v) is int]
        if enteros:
            out[nombre] = enteros[0]
    razones = [v for v in attrs.get("job-state-reasons", []) if isinstance(v, str)]
    if razones:
        out["job-state-reasons"] = razones
    return out


def _build_get_printer_attributes_request(printer_uri: str, *, request_id: int = 1) -> bytes:
    """Get-Printer-Attributes que pide solo el estado: printer-state, printer-state-reasons y printer-state-message."""
    pedidos = (b"printer-state", b"printer-state-reasons", b"printer-state-message")
    return (
        IPP_VERSION
        + struct.pack(">H", OP_GET_PRINTER_ATTRIBUTES)
        + struct.pack(">I", request_id)
        + bytes([TAG_OPERATION_ATTRS])
        + _attr(TAG_CHARSET,  b"attributes-charset",          b"utf-8")
        + _attr(TAG_LANGUAGE, b"attributes-natural-language", b"en")
        + _attr(TAG_URI,      b"printer-uri",                 printer_uri.encode("ascii"))
        + _attr(TAG_NAME,     b"requesting-user-name",        b"impresoras-pos")
        + _attr(TAG_KEYWORD,  b"requested-attributes",        pedidos[0])
        + b"".join(_attr(TAG_KEYWORD, b"", p) for p in pedidos[1:])
        + bytes([TAG_END_ATTRS])
    )


# ── Errores ─────────────────────────────────────────────────────────────────

class IPPError(Exception):
    """La impresora rechazó el trabajo: contestó un status IPP de error, o un HTTP que no es 2xx. No lo tomó."""

    def __init__(self, mensaje: str = "", status: int | None = None):
        super().__init__(mensaje)
        self.status = status


class IPPOcupada(IPPError):
    """La impresora contestó server-error-busy (0x0507): no tomó el trabajo y se puede repetir."""


class IPPSinConexion(Exception):
    """No se abrió la conexión (rechazada, sin ruta o sin respuesta al conectar): no se mandó nada y se puede repetir."""


class IPPResultadoDesconocido(Exception):
    """Se mandaron datos y no llegó una respuesta IPP (tiempo agotado, conexión cortada o respuesta que no es IPP): la
    impresora pudo haber tomado el trabajo, así que no se repite."""


# ── API pública ─────────────────────────────────────────────────────────────

async def print_pdf(
    printer_uri: str,
    pdf_bytes: bytes,
    *,
    copies: int = 1,
    document_format: str = "application/pdf",
    requesting_user: str = "anonymous",
    job_name: str = "dashboard-print",
    timeout: float = 30.0,
) -> dict:
    """
    Envía un PDF a una impresora IPP. Lanza httpx.HTTPError o IPPError en
    falla. Devuelve un dict con info del job.

    Args:
        printer_uri: URI completa, ej "ipp://192.168.1.42:631/ipp/print"
        pdf_bytes: contenido del PDF
        copies: número de copias (1..10)
        document_format: típicamente "application/pdf" o "application/octet-stream"

    Returns:
        { "status": "printed", "ipp_status": int, "bytes": int, "copies": int }
    """
    request = _build_print_job_request(
        printer_uri,
        pdf_bytes,
        copies=copies,
        document_format=document_format,
        requesting_user=requesting_user,
        job_name=job_name,
    )

    # IPP corre sobre HTTP. Convertimos ipp:// → http:// para la request real.
    http_url = printer_uri.replace("ipp://", "http://", 1).replace("ipps://", "https://", 1)

    headers = {
        "Content-Type": "application/ipp",
        "Content-Length": str(len(request)),
    }

    log.info(f"IPP Print-Job → {http_url} ({len(pdf_bytes)} bytes PDF, {copies} copias)")
    async with httpx.AsyncClient(timeout=timeout, verify=False) as client:
        response = await client.post(http_url, content=request, headers=headers)
        response.raise_for_status()

    status, reason = _parse_response_status(response.content)
    log.info(
        f"IPP response: status=0x{status:04X} ({reason}), "
        f"body[:32]={response.content[:32]!r}, "
        f"content-type={response.headers.get('content-type')}"
    )

    # 0x0000-0x00FF: successful (todo OK)
    # 0x0100-0x01FF: informational (todavía OK, atributos ignorados)
    # >= 0x0200: error
    if status < 0:
        raise IPPError(f"Respuesta IPP inválida: {reason}")
    if status >= 0x0200:
        raise IPPError(f"Impresora rechazó el job: {reason} (0x{status:04X})")

    return {
        "status": "printed",
        "ipp_status": status,
        "ipp_reason": reason,
        "bytes": len(pdf_bytes),
        "copies": copies,
    }



async def enviar_trabajo(
    printer_uri: str,
    datos: bytes,
    *,
    document_format: str,
    copies: int = 1,
    requesting_user: str = "anonymous",
    job_name: str = "dashboard-print",
    timeout: float = 120.0,
    timeout_conexion: float = 5.0,
) -> dict:
    """
    Un Print-Job con la falla clasificada, para saber si se puede repetir (1-dic-2026, cola de /document):

      IPPSinConexion           no se abrió la conexión: no se mandó nada; se puede repetir.
      IPPOcupada               contestó server-error-busy (0x0507): no tomó el trabajo; se puede repetir.
      IPPError                 lo rechazó (otro status IPP de error, o un HTTP que no es 2xx): no lo tomó; no se repite.
      IPPResultadoDesconocido  se mandaron datos y no llegó una respuesta IPP: pudo haberlo tomado; no se repite.

    timeout es la espera de cada escritura y de la respuesta. La Brother no contesta un Print-Job mientras imprime la hoja
    anterior (medido el 1-dic-2026: hasta 12,7 s entre hojas de un mismo documento), así que esa espera es normal, no una falla.
    Además, el pedido entero tiene un tope de 2 x timeout + timeout_conexion: una impresora que contesta de a gotas no lo estira.
    Cada llamada abre su propia conexión: un ConnectError quiere decir que no salió ningún byte.
    """
    request = _build_print_job_request(
        printer_uri,
        datos,
        copies=copies,
        document_format=document_format,
        requesting_user=requesting_user,
        job_name=job_name,
    )
    http_url = printer_uri.replace("ipp://", "http://", 1).replace("ipps://", "https://", 1)
    headers = {"Content-Type": "application/ipp"}

    log.info(f"IPP Print-Job → {http_url} ({len(datos)} bytes {document_format}, {copies} copias, {job_name})")
    t0 = time.monotonic()

    async def _post() -> httpx.Response:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=timeout_conexion), verify=False) as client:
            return await client.post(http_url, content=request, headers=headers)

    try:
        response = await asyncio.wait_for(_post(), 2 * timeout + timeout_conexion)
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise IPPSinConexion(f"{type(e).__name__}: {e}") from e
    except (httpx.UnsupportedProtocol, httpx.LocalProtocolError) as e:
        raise IPPError(f"No se pudo armar el pedido a la impresora: {type(e).__name__}: {e}") from e
    except (httpx.HTTPError, asyncio.TimeoutError) as e:
        raise IPPResultadoDesconocido(f"{type(e).__name__} tras {time.monotonic() - t0:.1f} s") from e
    segundos = time.monotonic() - t0

    if not response.is_success:
        log.info(f"IPP response: HTTP {response.status_code} en {segundos:.2f} s")
        raise IPPError(f"HTTP {response.status_code}")

    status, reason = _parse_response_status(response.content)
    attrs = _parse_job_attributes(response.content) if status >= 0 else {}
    log.info(
        f"IPP response: status=0x{max(status, 0):04X} ({reason}) en {segundos:.2f} s, "
        f"job-id={attrs.get('job-id')}, job-state={attrs.get('job-state')}"
    )
    if status < 0:
        raise IPPResultadoDesconocido(f"Respuesta IPP inválida: {reason}")
    if status == STATUS_SERVER_ERROR_BUSY:
        raise IPPOcupada(f"{reason} (0x{status:04X})", status=status)
    if status >= 0x0200:
        raise IPPError(f"{reason} (0x{status:04X})", status=status)

    return {
        "status": "printed",
        "ipp_status": status,
        "ipp_reason": reason,
        "bytes": len(datos),
        "copies": copies,
        "job_id": attrs.get("job-id"),
        "segundos": round(segundos, 2),
    }


async def estado_impresora(printer_uri: str, *, timeout: float = 5.0, timeout_conexion: float = 5.0) -> dict:
    """
    Get-Printer-Attributes con el estado de la impresora (1-dic-2026, contrato v2: se consulta antes de cada Print-Job).

    Devuelve {"estado": 3 idle | 4 processing | 5 stopped | None si no lo dijo, "razones": printer-state-reasons sin "none",
    "mensaje": printer-state-message o None}. Medido en la Brother el 1-dic-2026: contesta mientras imprime (processing) y dice
    media-empty, media-jam o cover-open en printer-state-reasons. Esta misma consulta, contra la Brother de la tienda ese día:
    0x0001 (no tiene printer-state-message), printer-state 3 y printer-state-reasons none, en 0,08 s.

      IPPSinConexion           no se abrió la conexión.
      IPPResultadoDesconocido  se abrió y no contestó a tiempo (timeout es la espera de cada escritura y de la respuesta).
      IPPOcupada               contestó server-error-busy (0x0507).
      IPPError                 contestó algo que no es un estado: un HTTP que no es 2xx, una respuesta que no es IPP o otro status de
                               error (por ejemplo, una impresora que no tiene la operación).
    """
    request = _build_get_printer_attributes_request(printer_uri)
    http_url = printer_uri.replace("ipp://", "http://", 1).replace("ipps://", "https://", 1)
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=timeout_conexion), verify=False) as client:
            response = await client.post(http_url, content=request, headers={"Content-Type": "application/ipp"})
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise IPPSinConexion(f"{type(e).__name__}: {e}") from e
    except (httpx.UnsupportedProtocol, httpx.LocalProtocolError) as e:
        raise IPPError(f"No se pudo armar la consulta a la impresora: {type(e).__name__}: {e}") from e
    except httpx.HTTPError as e:
        raise IPPResultadoDesconocido(f"{type(e).__name__} tras {time.monotonic() - t0:.1f} s") from e
    if not response.is_success:
        raise IPPError(f"HTTP {response.status_code}")
    status, reason = _parse_response_status(response.content)
    if status < 0:
        raise IPPError(f"Respuesta IPP inválida: {reason}")
    if status == STATUS_SERVER_ERROR_BUSY:
        raise IPPOcupada(f"{reason} (0x{status:04X})", status=status)
    if status >= 0x0200:
        raise IPPError(f"{reason} (0x{status:04X})", status=status)
    attrs = _leer_atributos(response.content)
    estados = [v for v in attrs.get("printer-state", []) if type(v) is int]
    mensajes = [v for v in attrs.get("printer-state-message", []) if isinstance(v, str) and v.strip()]
    return {
        "estado": estados[0] if estados else None,
        "razones": [v for v in attrs.get("printer-state-reasons", []) if isinstance(v, str) and v != "none"],
        "mensaje": mensajes[0].strip()[:120] if mensajes else None,
    }
