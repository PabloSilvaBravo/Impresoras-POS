"""Lo falso de las pruebas de /document: una impresora IPP y un servidor de PDF en 127.0.0.1, y ayudas para pedir."""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO

import httpx
from PIL import Image, ImageDraw

from app.config import PrinterConfig


# ── IPP de mentira ──────────────────────────────────────────────────────────

def _leer_pedido_ipp(cuerpo: bytes) -> dict:
    """Operación, atributos y documento de un pedido IPP (lo justo para las pruebas)."""
    op = struct.unpack(">H", cuerpo[2:4])[0]
    req_id = struct.unpack(">I", cuerpo[4:8])[0]
    attrs: dict[str, object] = {}
    i, nombre = 8, None
    while True:
        tag = cuerpo[i]
        i += 1
        if tag == 0x03:
            break
        if tag < 0x10:
            continue
        nlen = struct.unpack(">H", cuerpo[i:i + 2])[0]
        i += 2
        if nlen:
            nombre = cuerpo[i:i + nlen].decode()
        i += nlen
        vlen = struct.unpack(">H", cuerpo[i:i + 2])[0]
        i += 2
        valor = cuerpo[i:i + vlen]
        i += vlen
        attrs[nombre] = struct.unpack(">i", valor)[0] if tag in (0x21, 0x23) else valor.decode("utf-8", "replace")
    return {"op": op, "request_id": req_id, "attrs": attrs, "datos": cuerpo[i:]}


def _attr(tag: int, nombre: str, valor: bytes) -> bytes:
    n = nombre.encode()
    return bytes([tag]) + struct.pack(">H", len(n)) + n + struct.pack(">H", len(valor)) + valor


def _respuesta_ipp(status: int, request_id: int, job_id: int | None = None) -> bytes:
    r = b"\x02\x00" + struct.pack(">H", status) + struct.pack(">I", request_id)
    r += b"\x01" + _attr(0x47, "attributes-charset", b"utf-8") + _attr(0x48, "attributes-natural-language", b"en")
    if job_id is not None:
        r += b"\x02" + _attr(0x21, "job-id", struct.pack(">i", job_id)) + _attr(0x23, "job-state", struct.pack(">i", 3))
        r += _attr(0x44, "job-state-reasons", b"none")
    return r + b"\x03"


def _respuesta_estado(request_id: int, estado: int, razones: list[str], mensaje: str = "") -> bytes:
    """Get-Printer-Attributes como la Brother: printer-state (enum) y printer-state-reasons (1setOf keyword)."""
    r = b"\x02\x00\x00\x00" + struct.pack(">I", request_id)
    r += b"\x01" + _attr(0x47, "attributes-charset", b"utf-8") + _attr(0x48, "attributes-natural-language", b"en")
    r += b"\x04" + _attr(0x23, "printer-state", struct.pack(">i", estado))
    razones = razones or ["none"]
    r += _attr(0x44, "printer-state-reasons", razones[0].encode())
    r += b"".join(_attr(0x44, "", x.encode()) for x in razones[1:])
    if mensaje:
        r += _attr(0x41, "printer-state-message", mensaje.encode())
    return r + b"\x03"


IDLE, PROCESSING, STOPPED = 3, 4, 5


class ImpresoraFalsa:
    """Una impresora IPP de mentira, con un hilo por conexión (como la Brother, que acepta varias a la vez).

    Como la Brother medida el 1-dic-2026, no contesta un Print-Job mientras imprime el anterior: cada trabajo aceptado la deja
    ocupada `segundos_por_hoja` por cada copia que pide, y el siguiente espera ese tiempo antes de su respuesta. `guion` son las
    respuestas para los próximos Print-Job, en orden de llegada: "ok", "ocupada" (0x0507), "formato" (0x040A), "error" (0x0411),
    ("colgar", s): no contesta y cierra a los s segundos. Sin guion contesta `por_defecto`, salvo los formatos de `rechaza` (0x040A).

    Get-Printer-Attributes, también como la Brother: contesta aunque esté imprimiendo, con printer-state 4 (processing) mientras
    imprime (lo suyo o un trabajo ajeno), 5 (stopped) mientras `detenida` tenga razones (por ejemplo ["media-empty-error"]) y 3
    (idle) si no. Un Print-Job que llega detenida espera a que la destapen para contestar. `trabajo_ajeno(s)`: alguien que imprime
    directo a la impresora (Simón desde su computador) la deja ocupada s segundos. `detener_tras = (n, razones)`: se queda sin papel
    al aceptar el trabajo número n. `guion_estado`: respuestas para las próximas consultas: "normal", "no_soporta" (0x0501),
    "ocupada" (0x0507) o ("colgar", s). Sin guion contesta `estado_por_defecto`.
    """

    def __init__(self, puerto: int = 0, segundos_por_hoja: float = 0.05, rechaza: tuple[str, ...] = ()):
        self.segundos_por_hoja = segundos_por_hoja
        self.rechaza = set(rechaza)
        self.guion: list = []
        self.por_defecto = "ok"
        self.pedidos: list[dict] = []     # todos los Print-Job que llegaron, con lo que se contestó
        self.aceptados: list[dict] = []   # los que la impresora tomó, en el orden en que los tomó
        self.consultas: list[dict] = []   # los Get-Printer-Attributes, con el estado que se contestó
        self.ajenos: list[dict] = []      # trabajos ajenos (de otro computador), con su inicio y su fin
        self.detenida: list[str] = []
        self.detener_tras: tuple[int, list[str]] | None = None
        self.guion_estado: list = []
        self.estado_por_defecto = "normal"
        self._lock = threading.Lock()
        self._libre_desde = 0.0
        self._job_id = 100
        falsa = self

        class Manejador(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # silencio
                pass

            def do_POST(self):
                cuerpo = self.rfile.read(int(self.headers["Content-Length"]))
                pedido = _leer_pedido_ipp(cuerpo)
                if pedido["op"] == 0x000B:
                    falsa._consulta(self, pedido)
                else:
                    falsa._atender(self, pedido)

        self.servidor = ThreadingHTTPServer(("127.0.0.1", puerto), Manejador)
        self.servidor.daemon_threads = True
        self.puerto = self.servidor.server_address[1]
        self._hilo = threading.Thread(target=self.servidor.serve_forever, daemon=True)
        self._hilo.start()

    @property
    def uri(self) -> str:
        return f"ipp://127.0.0.1:{self.puerto}/ipp/print"

    def estado(self) -> str:
        """idle, processing o stopped, ahora."""
        with self._lock:
            return self._estado(time.monotonic())

    def _estado(self, ahora: float) -> str:
        if self.detenida:
            return "stopped"
        return "processing" if ahora < self._libre_desde else "idle"

    def trabajo_ajeno(self, segundos: float) -> None:
        """Alguien imprime directo a la impresora: la deja ocupada `segundos`, después de lo que ya tenía."""
        with self._lock:
            ahora = time.monotonic()
            inicio = max(ahora, self._libre_desde)
            self._libre_desde = inicio + segundos
            self.ajenos.append({"inicio": inicio, "fin": self._libre_desde})

    def _consulta(self, h: BaseHTTPRequestHandler, p: dict) -> None:
        with self._lock:
            accion = self.guion_estado.pop(0) if self.guion_estado else self.estado_por_defecto
            ahora = time.monotonic()
            estado = self._estado(ahora)
            self.consultas.append({"t": ahora, "estado": estado, "accion": accion if isinstance(accion, str) else accion[0]})
            razones = list(self.detenida)
        if isinstance(accion, tuple) and accion[0] == "colgar":
            time.sleep(accion[1])
            h.close_connection = True
            return
        if accion == "no_soporta":
            cuerpo = _respuesta_ipp(0x0501, p["request_id"])
        elif accion == "ocupada":
            cuerpo = _respuesta_ipp(0x0507, p["request_id"])
        else:
            cuerpo = _respuesta_estado(p["request_id"], {"idle": IDLE, "processing": PROCESSING, "stopped": STOPPED}[estado],
                                       razones, "Sin papel" if razones else "")
        h.send_response(200)
        h.send_header("Content-Type", "application/ipp")
        h.send_header("Content-Length", str(len(cuerpo)))
        h.end_headers()
        h.wfile.write(cuerpo)

    def _atender(self, h: BaseHTTPRequestHandler, p: dict) -> None:
        a = p["attrs"]
        llegada = time.monotonic()
        estado_al_llegar = self.estado()
        fin_espera = llegada + 30
        while self.detenida and time.monotonic() < fin_espera:  # detenida: no contesta hasta que la destapen
            time.sleep(0.01)
        with self._lock:
            accion = self.guion.pop(0) if self.guion else (
                "formato" if a.get("document-format") in self.rechaza else self.por_defecto)
            ahora = time.monotonic()
            registro = {"usuario": a.get("requesting-user-name"), "job_name": a.get("job-name"),
                        "formato": a.get("document-format"), "copies": a.get("copies"), "datos": p["datos"],
                        "accion": accion if isinstance(accion, str) else accion[0], "t": ahora, "llegada": llegada,
                        "estado_al_llegar": estado_al_llegar}
            self.pedidos.append(registro)
            espera = 0.0
            if accion == "ok":
                inicio = max(ahora, self._libre_desde)
                copias = a.get("copies") if isinstance(a.get("copies"), int) and a.get("copies") > 0 else 1
                self._libre_desde = inicio + self.segundos_por_hoja * copias   # imprime todas las copias antes de quedar libre
                espera = inicio - ahora
                self._job_id += 1
                job_id = self._job_id
                self.aceptados.append(registro)
                if self.detener_tras is not None and len(self.aceptados) == self.detener_tras[0]:
                    self.detenida = list(self.detener_tras[1])
        if isinstance(accion, tuple) and accion[0] == "colgar":
            time.sleep(accion[1])
            h.close_connection = True
            return
        status = {"ok": 0x0000, "ocupada": 0x0507, "formato": 0x040A, "error": 0x0411}[accion]
        if espera > 0:
            time.sleep(espera)
        cuerpo = _respuesta_ipp(status, p["request_id"], job_id if accion == "ok" else None)
        h.send_response(200)
        h.send_header("Content-Type", "application/ipp")
        h.send_header("Content-Length", str(len(cuerpo)))
        h.end_headers()
        h.wfile.write(cuerpo)

    def orden(self) -> list[str]:
        """Los trabajos aceptados como 'usuario:job_name', en orden."""
        return [f"{r['usuario']}:{r['job_name']}" for r in self.aceptados]

    def cerrar(self) -> None:
        self.servidor.shutdown()
        self.servidor.server_close()


# ── PDF ─────────────────────────────────────────────────────────────────────

def hacer_pdf(paginas: int, rotulo: str = "doc", apaisado: bool = False) -> bytes:
    """Un PDF A4 (595 x 842 pt) con el rótulo y el número de página escritos en cada una."""
    tam = (842, 595) if apaisado else (595, 842)
    imgs = []
    for i in range(1, paginas + 1):
        im = Image.new("RGB", tam, "white")
        d = ImageDraw.Draw(im)
        d.rectangle([40, 40, 300, 120], outline=(0, 0, 0), width=3)
        d.text((60, 70), f"{rotulo} pagina {i}", fill=(0, 0, 0))
        d.rectangle([400, 700, 520, 780], fill=(200, 30, 30))
        imgs.append(im)
    buf = BytesIO()
    imgs[0].save(buf, "PDF", resolution=72.0, save_all=True, append_images=imgs[1:])
    return buf.getvalue()


class ServidorPDF:
    """Sirve /<nombre> en 127.0.0.1. rutas[nombre]: bytes (200, application/pdf) o (status, cuerpo, content_type).
    demoras[nombre]: segundos antes de contestar. goteo[nombre] = (bytes, segundos): manda el cuerpo de a pedazos, con esa pausa
    entre uno y otro (cada lectura llega a tiempo, la bajada entera no)."""

    def __init__(self):
        self.rutas: dict[str, object] = {}
        self.demoras: dict[str, float] = {}
        self.goteo: dict[str, tuple[int, float]] = {}
        self.pedidos: list[str] = []
        servidor = self

        class Manejador(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                nombre = self.path.lstrip("/").split("?")[0]
                servidor.pedidos.append(nombre)
                r = servidor.rutas.get(nombre)
                if r is None:
                    r = (404, b"no", "text/plain")
                if isinstance(r, bytes):
                    r = (200, r, "application/pdf")
                status, cuerpo, tipo = r
                try:
                    time.sleep(servidor.demoras.get(nombre, 0))
                    self.send_response(status)
                    self.send_header("Content-Type", tipo)
                    self.send_header("Content-Length", str(len(cuerpo)))
                    self.end_headers()
                    if nombre in servidor.goteo:
                        trozo, pausa = servidor.goteo[nombre]
                        for i in range(0, len(cuerpo), trozo):
                            self.wfile.write(cuerpo[i:i + trozo])
                            self.wfile.flush()
                            time.sleep(pausa)
                    else:
                        self.wfile.write(cuerpo)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # quien bajaba cortó

        self.servidor = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
        self.servidor.daemon_threads = True
        threading.Thread(target=self.servidor.serve_forever, daemon=True).start()

    def url(self, nombre: str) -> str:
        # Con firma en la consulta, como los enlaces del dashboard: no debe aparecer en el registro.
        return f"http://127.0.0.1:{self.servidor.server_address[1]}/{nombre}?firma=SECRETO123"

    def cerrar(self) -> None:
        self.servidor.shutdown()
        self.servidor.server_close()


def puerto_libre() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p



def brother(uri: str, **kw) -> PrinterConfig:
    kw.setdefault("ipp_busy_retry_s", 1.0)
    kw.setdefault("ipp_timeout_s", 5.0)
    kw.setdefault("espera_impresora_max_s", 1.0)
    return PrinterConfig(id="brother", name="Brother de prueba", device=uri, model="dcp-t720dw", protocol="ipp", **kw)


def cliente(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pi", timeout=30)


async def documento(c: httpx.AsyncClient, url: str, usuario: str, copies: int = 1, printer: str = "brother",
                    espera_max_s: int | None = None) -> httpx.Response:
    cuerpo = {"pdf_url": url, "copies": copies, "requesting_user_name": usuario}
    if espera_max_s is not None:
        cuerpo["espera_max_s"] = espera_max_s
    return await c.post(f"/document/{printer}", json=cuerpo)


async def esperar_vacia(colas, max_s: float = 10.0) -> None:
    fin = time.monotonic() + max_s
    while colas.ocupadas():
        assert time.monotonic() < fin, f"la cola no se vació: {colas.estado()}"
        await asyncio.sleep(0.02)
