"""Contrato v2 de /document (1-dic-2026), contra la impresora IPP falsa: la Brother ocupada o detenida antes de cada hoja, el plazo
espera_max_s del pedido, el código sin_respuesta, los topes de la preparación y el registro sin enlaces con llave."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import shutil
import threading
import time

import pytest

from app import cola_ipp, ipp_client
from falsos import brother, cliente, documento, esperar_vacia, hacer_pdf, puerto_libre

CLAVES_DETALLE = ["codigo", "paginas_total", "paginas_enviadas", "pagina_fallida", "resultado_desconocido", "mensaje",
                  "estado_impresora", "razones"]


def correr(coro, tope: float = 20.0):
    """asyncio.run con tope: una cola detenida hace caer la prueba en vez de colgarla."""
    return asyncio.run(asyncio.wait_for(coro, tope))


def detalle(r) -> tuple:
    d = r.json()["detail"]
    assert list(d) == CLAVES_DETALLE, d
    return d["codigo"], d["paginas_total"], d["paginas_enviadas"], d["pagina_fallida"], d["resultado_desconocido"]


def impresora_de(r) -> tuple:
    """estado_impresora y razones del detalle (campos estructurados de ocupada_agotada, 1-dic-2026)."""
    d = r.json()["detail"]
    return d["estado_impresora"], d["razones"]


# ── La Brother ocupada o detenida: se espera sin mandar nada ───────────────

def test_trabajo_ajeno_largo_se_espera_sin_mandar_nada_y_cada_hoja_sale_una_vez(pi, impresora, pdfs):
    """Simón imprime desde su computador directo a la Brother: el documento espera a que termine, sin mandarle nada encima."""
    impresora.segundos_por_hoja = 0.1
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=5.0))
    pdfs.rutas["a"] = hacer_pdf(2, "A")
    impresora.trabajo_ajeno(0.8)

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["espera_impresora_s"] >= 0.3 and j["reintentos"] == 0
    assert impresora.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2"]
    assert len(impresora.pedidos) == 2
    # nada llegó mientras imprimía lo de Simón ni mientras imprimía la hoja anterior
    assert [p["estado_al_llegar"] for p in impresora.pedidos] == ["idle", "idle"]
    assert impresora.pedidos[0]["llegada"] >= impresora.ajenos[0]["fin"]
    assert "processing" in [c["estado"] for c in impresora.consultas]


def test_sin_papel_espera_y_sale_al_reponerlo(pi, impresora, pdfs):
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=5.0))
    pdfs.rutas["a"] = hacer_pdf(1, "A")
    impresora.detenida = ["media-empty-error"]
    threading.Timer(0.5, lambda: impresora.detenida.clear()).start()

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert r.json()["espera_impresora_s"] > 0.1
    assert [p["estado_al_llegar"] for p in impresora.pedidos] == ["idle"]
    assert "stopped" in [c["estado"] for c in impresora.consultas]


def test_sin_papel_todo_el_rato_es_ocupada_agotada_sin_mandar_nada(pi, impresora, pdfs):
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=0.6))
    pdfs.rutas["a"] = hacer_pdf(2, "A")
    impresora.detenida = ["media-empty-error"]

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    t0 = time.monotonic()
    r = correr(prueba())
    assert r.status_code == 503
    assert detalle(r) == ("ocupada_agotada", 2, 0, 1, False)
    assert "media-empty-error" in r.json()["detail"]["mensaje"]
    assert impresora_de(r) == ("detenida", ["media-empty"])
    assert impresora.pedidos == []  # ni un byte del documento
    assert time.monotonic() - t0 < 3


def test_se_acaba_el_papel_despues_de_la_primera_hoja(pi, impresora, pdfs):
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=0.6))
    pdfs.rutas["a"] = hacer_pdf(3, "A")
    impresora.detener_tras = (1, ["media-empty-error"])

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A", espera_max_s=30)

    r = correr(prueba())
    assert r.status_code == 503
    assert detalle(r) == ("ocupada_agotada", 3, 1, 2, True)
    assert impresora_de(r) == ("detenida", ["media-empty"])
    assert impresora.orden() == ["A:dashboard-brother-p1"]
    assert len(impresora.pedidos) == 1  # la hoja 2 no se mandó a la impresora detenida


def test_consulta_de_estado_sin_respuesta_es_impresora_no_responde(pi, impresora, pdfs, monkeypatch):
    """La consulta conecta y no contesta: también cuenta como sin respuesta, y a la tercera seguida no se espera más."""
    monkeypatch.setattr(cola_ipp, "CONSULTA_TIMEOUT_S", 0.2)
    impresora.estado_por_defecto = ("colgar", 0.5)
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=5.0))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            r = await documento(c, pdfs.url("a"), "A")
            return r, time.monotonic() - t0

    r, t = correr(prueba())
    assert r.status_code == 503
    assert detalle(r) == ("impresora_no_responde", 1, 0, 1, False)
    assert "no respondió a 3 consultas seguidas" in r.json()["detail"]["mensaje"]
    assert impresora_de(r) == (None, [])
    assert impresora.pedidos == [] and len(impresora.consultas) == 3
    assert t < 2.5, t  # no los 5 s de espera_impresora_max_s


def test_impresora_que_no_dice_su_estado_se_manda_como_antes(pi, impresora, pdfs, caplog):
    impresora.estado_por_defecto = "no_soporta"
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas["a"] = hacer_pdf(2, "A")
    caplog.set_level(logging.WARNING, logger="app.cola_ipp")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert r.json()["espera_impresora_s"] == 0
    assert impresora.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2"]
    assert sum("no dice su estado" in m.getMessage() for m in caplog.records) <= 1


def test_consulta_que_contesta_ocupada_0x0507_se_espera(pi, impresora, pdfs):
    impresora.guion_estado = ["ocupada", "ocupada"]
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert [c["accion"] for c in impresora.consultas][:3] == ["ocupada", "ocupada", "normal"]
    assert len(impresora.pedidos) == 1


def test_estado_impresora_lee_lo_que_contesta_la_brother(impresora):
    impresora.detenida = ["media-empty-error", "cover-open-error"]
    e = asyncio.run(ipp_client.estado_impresora(impresora.uri))
    assert e == {"estado": 5, "razones": ["media-empty-error", "cover-open-error"], "mensaje": "Sin papel"}
    impresora.detenida = []
    impresora.trabajo_ajeno(5)
    assert asyncio.run(ipp_client.estado_impresora(impresora.uri))["estado"] == 4


# ── El plazo del pedido (espera_max_s) ──────────────────────────────────────

def test_plazo_que_vence_en_la_cola_responde_al_vencer_y_nunca_se_manda(pi, impresora, pdfs):
    impresora.segundos_por_hoja = 0.6
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=5.0))
    pdfs.rutas.update(a=hacer_pdf(3, "A"), b=hacer_pdf(1, "B"), c=hacer_pdf(1, "C"))

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            await asyncio.sleep(0.05)
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B", espera_max_s=1))
            await asyncio.sleep(0.05)
            tc = asyncio.create_task(documento(c, pdfs.url("c"), "C"))
            rb = await tb
            t_b = time.monotonic() - t0
            durante = (await c.get("/health")).json()["colas"]
            ra, rc = await asyncio.gather(ta, tc)
            return ra, rb, rc, t_b, durante

    ra, rb, rc, t_b, durante = correr(prueba())
    assert (ra.status_code, rb.status_code, rc.status_code) == (200, 503, 200)
    assert detalle(rb)[0] == "ocupada_agotada" and detalle(rb)[2:] == (0, 1, False)
    assert "plazo de 1 s" in rb.json()["detail"]["mensaje"]
    assert impresora_de(rb) == ("ocupada", [])
    assert 0.9 <= t_b < 1.5, t_b  # respondió al vencer, sin esperar que A terminara (unos 2 s)
    assert durante == {"brother": {"en_curso": True, "esperando": 1}}  # B ya salió de la cola, C sigue
    assert impresora.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2", "A:dashboard-brother-p3",
                                 "C:dashboard-brother-p1"]
    assert all(p["usuario"] != "B" for p in impresora.pedidos)


def test_plazo_que_vence_esperando_que_simon_termine(pi, impresora, pdfs):
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=10.0))
    pdfs.rutas["a"] = hacer_pdf(2, "A")
    impresora.trabajo_ajeno(2.0)

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            r = await documento(c, pdfs.url("a"), "A", espera_max_s=1)
            t = time.monotonic() - t0
            await asyncio.sleep(max(0.0, impresora.ajenos[0]["fin"] - time.monotonic()) + 0.3)  # Simón terminó
            return r, t

    r, t = correr(prueba())
    assert r.status_code == 503
    assert detalle(r) == ("ocupada_agotada", 2, 0, 1, False)
    assert "plazo de 1 s" in r.json()["detail"]["mensaje"] and "ocupada" in r.json()["detail"]["mensaje"]
    assert impresora_de(r) == ("ocupada", [])
    assert 0.9 <= t < 1.6, t
    assert impresora.pedidos == []  # tampoco salió después, cuando la Brother quedó libre


def test_plazo_que_vence_mientras_baja_el_pdf(pi, impresora, pdfs):
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas["a"] = hacer_pdf(1, "A")
    pdfs.demoras["a"] = 2.0

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            r = await documento(c, pdfs.url("a"), "A", espera_max_s=1)
            return r, time.monotonic() - t0

    r, t = correr(prueba())
    assert r.status_code == 503
    assert detalle(r)[0] == "ocupada_agotada" and detalle(r)[2] == 0 and detalle(r)[4] is False
    assert "seguía bajando" in r.json()["detail"]["mensaje"]
    assert impresora_de(r) == (None, [])  # no fue la impresora: el PDF no estaba listo
    assert 0.9 <= t < 1.6, t
    assert impresora.pedidos == []


def test_plazo_corta_los_reintentos_por_ocupada_de_la_primera_hoja(pi, impresora, pdfs, monkeypatch):
    """Si el próximo intento cae después del plazo, responde ahí mismo: no duerme la espera para fallar tarde."""
    monkeypatch.setattr(cola_ipp, "ESPERAS_S", (2.0,))
    impresora.por_defecto = "ocupada"
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", ipp_busy_retry_s=10.0))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            r = await documento(c, pdfs.url("a"), "A", espera_max_s=1)
            return r, time.monotonic() - t0

    r, t = correr(prueba())
    assert r.status_code == 503
    assert detalle(r) == ("ocupada_agotada", 1, 0, 1, False)
    assert "plazo de 1 s" in r.json()["detail"]["mensaje"] and "0x0507" in r.json()["detail"]["mensaje"]
    assert impresora_de(r) == ("ocupada", [])
    assert t < 1.2, t  # ni los 10 s de ipp_busy_retry_s ni la espera de 2 s pasado el plazo
    assert impresora.aceptados == [] and len(impresora.pedidos) == 1


def test_plazo_no_corta_un_documento_que_ya_saco_su_primera_hoja(pi, impresora, pdfs):
    """Pasado el plazo con la hoja 1 ya en la bandeja, cortar dejaría medio documento: sigue hasta el final."""
    impresora.segundos_por_hoja = 0.6
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=5.0))
    pdfs.rutas["a"] = hacer_pdf(3, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A", espera_max_s=1)

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert impresora.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2", "A:dashboard-brother-p3"]


def test_sin_plazo_espera_lo_que_haga_falta_como_antes(pi, impresora, pdfs):
    impresora.segundos_por_hoja = 0.4
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=5.0))
    pdfs.rutas.update(a=hacer_pdf(3, "A"), b=hacer_pdf(1, "B"))

    async def prueba():
        async with cliente(pi.app) as c:
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            await asyncio.sleep(0.05)
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B"))
            return await asyncio.gather(ta, tb)

    ra, rb = correr(prueba())
    assert (ra.status_code, rb.status_code) == (200, 200)
    assert rb.json()["espera_cola_s"] > 0.8


@pytest.mark.parametrize("valor", [-1, "abc", 1.5])
def test_espera_max_s_invalido_es_422_y_no_encola(pi, impresora, pdfs, valor):
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await c.post("/document/brother", json={"pdf_url": pdfs.url("a"), "espera_max_s": valor})

    r = correr(prueba())
    assert r.status_code == 422
    assert impresora.pedidos == [] and pi.colas.estado() == {}


# ── Topes de la preparación: la cola nunca queda detenida por un documento ─

def test_bajada_de_a_gotas_se_corta_y_la_cola_sigue(pi, impresora, pdfs, monkeypatch):
    monkeypatch.setattr(cola_ipp, "BAJADA_MAX_S", 0.6)
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas.update(gotas=hacer_pdf(1, "G"), b=hacer_pdf(1, "B"))
    pdfs.goteo["gotas"] = (2000, 0.2)  # cada pedazo llega a tiempo; el PDF entero tardaría unos 1,4 s

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            tg = asyncio.create_task(documento(c, pdfs.url("gotas"), "G"))
            await asyncio.sleep(0.02)
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B"))
            rg = await tg
            t_g = time.monotonic() - t0
            return rg, await tb, t_g

    rg, rb, t_g = correr(prueba())
    assert rg.status_code == 503
    assert detalle(rg) == ("bajada_fallida", 0, 0, None, False)
    assert "no terminó de bajar en 0.6 s" in rg.json()["detail"]["mensaje"]
    assert t_g < 1.1, t_g
    assert rb.status_code == 200
    assert impresora.orden() == ["B:dashboard-brother-p1"]


def test_preparacion_colgada_no_detiene_la_cola(pi, impresora, pdfs, monkeypatch):
    """Una conversión que no vuelve (un pdftoppm pegado): al turno se le acaba la espera, responde conversion_fallida sin haber
    mandado nada, suelta la conversión para el siguiente y la cola sigue."""
    monkeypatch.setattr(cola_ipp, "PREPARACION_MAX_S", 0.6)
    soltar = threading.Event()
    original = cola_ipp._pdf_a_jpeg
    llamadas = []

    def convertir(pdf, paginas, cancelado=None):
        llamadas.append(paginas)
        if paginas == 4:
            soltar.wait(10)  # se queda pegado en su hilo
            if cancelado is not None and cancelado.is_set():
                raise RuntimeError("cancelada")
        return original(pdf, paginas, cancelado)

    monkeypatch.setattr(cola_ipp, "_pdf_a_jpeg", convertir)
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas.update(pegado=hacer_pdf(4, "P"), b=hacer_pdf(1, "B"))

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            tp = asyncio.create_task(documento(c, pdfs.url("pegado"), "P"))
            await asyncio.sleep(0.1)
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B"))
            rp = await tp
            t_p = time.monotonic() - t0
            try:
                rb = await asyncio.wait_for(tb, 5)
            finally:
                soltar.set()
            return rp, rb, t_p

    rp, rb, t_p = correr(prueba())
    assert rp.status_code == 503
    assert detalle(rp) == ("conversion_fallida", 4, 0, None, False)
    assert "no terminó de prepararse" in rp.json()["detail"]["mensaje"]
    assert t_p < 1.5, t_p
    assert rb.status_code == 200, rb.text
    assert impresora.orden() == ["B:dashboard-brother-p1"]
    assert llamadas == [4, 1]


@pytest.fixture
def poppler_pegado(tmp_path, monkeypatch):
    """Un pdftoppm o pdfinfo que se queda pegado (como con un PDF malicioso), primero en el PATH. Anota su PID para revisar que
    pdf2image lo mató al vencer el tope."""
    reales = {n: shutil.which(n) for n in ("pdftoppm", "pdfinfo")}
    pids = tmp_path / "pids"

    def pegar(nombre: str) -> None:
        guion = tmp_path / nombre
        guion.write_text(
            "#!/bin/sh\n"
            f'for a in "$@"; do [ "$a" = "-v" ] && exec "{reales[nombre]}" -v; done\n'
            f'echo $$ >> "{pids}"\n'
            "exec sleep 30\n")
        guion.chmod(0o755)

    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(cola_ipp, "POPPLER_TIMEOUT_S", 0.5)

    class Poppler:
        def __init__(self):
            self.pegar = pegar

        def vivos(self) -> list[int]:
            if not pids.exists():
                return []
            vivos = []
            for pid in map(int, pids.read_text().split()):
                try:
                    os.kill(pid, 0)
                    vivos.append(pid)
                except ProcessLookupError:
                    pass
            return vivos

    p = Poppler()
    yield p
    for pid in p.vivos():
        os.kill(pid, 9)


@pytest.mark.parametrize("fmt,binario,se_lee", [
    ("image/jpeg", "pdftoppm", True),
    ("image/pwg-raster", "pdftoppm", True),
    ("image/jpeg", "pdfinfo", False),
])
def test_poppler_pegado_se_mata_al_vencer_su_tope(pi, impresora, pdfs, poppler_pegado, fmt, binario, se_lee):
    poppler_pegado.pegar(binario)
    pi.usar(brother(impresora.uri, ipp_format=fmt))
    pdfs.rutas["a"] = hacer_pdf(2, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            r = await documento(c, pdfs.url("a"), "A")
            return r, time.monotonic() - t0

    r, t = correr(prueba())
    assert r.status_code == 503
    d = r.json()["detail"]
    assert (d["codigo"], d["paginas_enviadas"], d["resultado_desconocido"]) == ("conversion_fallida", 0, False)
    assert "PDFPopplerTimeoutError" in d["mensaje"]
    assert d["paginas_total"] == (2 if se_lee else 0)
    assert t < 3, t  # sin el tope, el pdftoppm pegado duraba 30 s
    assert poppler_pegado.vivos() == []  # pdf2image lo mató
    assert impresora.pedidos == []


def test_los_topes_son_los_acordados():
    assert (cola_ipp.BAJADA_MAX_S, cola_ipp.POPPLER_TIMEOUT_S, cola_ipp.PREPARACION_MAX_S, cola_ipp.CONSULTA_CADA_S) == \
        (30.0, 60, 90.0, 1.5)
    # la Brother apagada: 3 consultas seguidas sin respuesta, cada 2,5 s y hasta 3 s para conectar (5 a 9 s); 15 s por copia
    assert (cola_ipp.CONSULTAS_SIN_RESPUESTA, cola_ipp.CONSULTA_SIN_RESPUESTA_CADA_S, cola_ipp.CONSULTA_CONEXION_S,
            cola_ipp.SEG_POR_COPIA) == (3, 2.5, 3.0, 15.0)


# ── La Brother apagada o sin red: impresora_no_responde sin la espera larga ─

def _contar_consultas(monkeypatch, demora: float = 0.0, falla: bool = False) -> list:
    """Anota cuándo parte cada consulta de estado. demora: lo que tarda en volver; falla: no conecta (como la Brother apagada)."""
    partidas = []
    original = ipp_client.estado_impresora

    async def estado(uri, **kw):
        partidas.append(time.monotonic())
        if demora:
            await asyncio.sleep(demora)
        if falla:
            raise ipp_client.IPPSinConexion("ConnectError: [Errno 113] No route to host")
        return await original(uri, **kw)

    monkeypatch.setattr(ipp_client, "estado_impresora", estado)
    return partidas


def test_brother_apagada_antes_de_la_primera_hoja_responde_a_la_tercera_consulta(pi, pdfs, monkeypatch):
    """La Brother apagada o sin red no es una Brother ocupada: no se esperan los 60 s de espera_impresora_max_s ni el plazo del
    pedido (65 s en el POS). A la tercera consulta seguida sin conexión, impresora_no_responde sin haber mandado nada."""
    partidas = _contar_consultas(monkeypatch)
    pi.usar(brother(f"ipp://127.0.0.1:{puerto_libre()}/ipp/print", ipp_format="image/jpeg", espera_impresora_max_s=60.0,
                    ipp_busy_retry_s=45.0))
    pdfs.rutas["a"] = hacer_pdf(2, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            r = await documento(c, pdfs.url("a"), "A", espera_max_s=65)
            return r, time.monotonic() - t0

    r, t = correr(prueba())
    assert r.status_code == 503
    assert detalle(r) == ("impresora_no_responde", 2, 0, 1, False)
    assert "no respondió a 3 consultas seguidas" in r.json()["detail"]["mensaje"]
    assert impresora_de(r) == (None, [])
    assert len(partidas) == 3
    assert t < 2, t  # antes: 60 s


@pytest.mark.parametrize("demora,separacion", [(0.0, 0.25), (0.4, 0.4)])
def test_consultas_sin_respuesta_parten_cada_tanto_desde_que_parte_la_anterior(pi, impresora, pdfs, monkeypatch, demora,
                                                                                separacion):
    """Tras una consulta sin respuesta, la siguiente parte CONSULTA_SIN_RESPUESTA_CADA_S después de que partió esa, o altiro si
    tardó más. En la tienda (2,5 s y hasta 3 s para conectar): con la conexión rechazada responde a los 5 s; con la Brother
    apagada, cuando la red tarda unos 3 s en decir que no está, a los 9 s."""
    monkeypatch.setattr(cola_ipp, "CONSULTA_SIN_RESPUESTA_CADA_S", 0.25)
    partidas = _contar_consultas(monkeypatch, demora=demora, falla=True)
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=10.0))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert detalle(r) == ("impresora_no_responde", 1, 0, 1, False)
    assert len(partidas) == 3
    for a, b in zip(partidas, partidas[1:]):
        assert separacion - 0.03 <= b - a < separacion + 0.15, [round(y - x, 3) for x, y in zip(partidas, partidas[1:])]
    assert impresora.pedidos == []


def test_una_respuesta_entre_medio_reinicia_la_cuenta(pi, impresora, pdfs):
    """Son 3 consultas seguidas: si la Brother contesta (aunque sea ocupada) entre medio, la cuenta parte de nuevo."""
    impresora.guion_estado = [("colgar", 0.05), ("colgar", 0.05), "ocupada", ("colgar", 0.05), ("colgar", 0.05)]
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=5.0))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert [c["accion"] for c in impresora.consultas] == ["colgar", "colgar", "ocupada", "colgar", "colgar", "normal"]
    assert impresora.orden() == ["A:dashboard-brother-p1"]


def test_brother_sin_red_despues_de_la_primera_hoja_se_espera_hasta_el_tope(pi, impresora, pdfs):
    """Desde la hoja 2 no se corta a las 3 consultas: la hoja 1 ya está en la bandeja y cortar dejaría medio documento. Se espera
    hasta el tope, como antes, y si la Brother vuelve el documento termina."""
    impresora.guion_estado = ["normal"] + [("colgar", 0.05)] * 5
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=5.0))
    pdfs.rutas["a"] = hacer_pdf(2, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert [c["accion"] for c in impresora.consultas][:7] == ["normal"] + ["colgar"] * 5 + ["normal"]
    assert impresora.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2"]


# ── estado_impresora y razones en ocupada_agotada ───────────────────────────

def test_razones_base_sin_none_ni_sufijo_de_gravedad():
    assert cola_ipp.razones_base(["media-empty-error", "none", "cover-open-report", "media-empty-warning", "Media-Jam",
                                  "marker-supply-low-report", ""]) == ["media-empty", "cover-open", "media-jam",
                                                                       "marker-supply-low"]
    assert cola_ipp.razones_base(None) == [] and cola_ipp.razones_base(["none"]) == []


def test_vence_en_la_cola_detras_de_la_brother_sin_papel_dice_detenida(pi, impresora, pdfs):
    """El documento de adelante espera papel: el que vence en la cola dice detenida y por qué, no solo ocupada."""
    impresora.detenida = ["media-empty-error", "media-needed-error"]
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=5.0))
    pdfs.rutas.update(a=hacer_pdf(1, "A"), b=hacer_pdf(1, "B"))

    async def prueba():
        async with cliente(pi.app) as c:
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            await asyncio.sleep(0.05)
            rb = await documento(c, pdfs.url("b"), "B", espera_max_s=1)
            impresora.detenida.clear()  # repusieron el papel: A sale
            return await ta, rb

    ra, rb = correr(prueba())
    assert ra.status_code == 200, ra.text
    assert detalle(rb) == ("ocupada_agotada", 1, 0, 1, False)
    assert impresora_de(rb) == ("detenida", ["media-empty", "media-needed"])
    assert "detrás del documento 1" in rb.json()["detail"]["mensaje"] and "detenida" in rb.json()["detail"]["mensaje"]
    assert impresora.orden() == ["A:dashboard-brother-p1"]


# ── Copias: el tope de espera de la hoja 2 en adelante sube con ellas ───────

def test_dos_hojas_y_cuatro_copias_la_hoja_2_espera_las_copias_de_la_1(pi, impresora, pdfs, monkeypatch):
    """La Brother imprime las 4 copias de la hoja 1 antes de quedar libre. Con el tope de siempre la hoja 2 quedaba
    ocupada_agotada con la hoja 1 ya en la bandeja; ahora el tope de la hoja 2 es espera_impresora_max_s + 3 x SEG_POR_COPIA."""
    monkeypatch.setattr(cola_ipp, "SEG_POR_COPIA", 0.4)
    impresora.segundos_por_hoja = 0.3  # por copia: la hoja 1 con 4 copias la deja imprimiendo 1,2 s
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=0.6))  # 0,6 + 3 x 0,4 = 1,8 s
    pdfs.rutas["a"] = hacer_pdf(2, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A", copies=4)

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert impresora.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2"]
    assert [p["copies"] for p in impresora.pedidos] == [4, 4]
    assert [p["estado_al_llegar"] for p in impresora.pedidos] == ["idle", "idle"]  # la hoja 2 no llegó encima de las copias
    assert r.json()["espera_impresora_s"] >= 1.0


def test_las_copias_no_suben_el_tope_de_la_primera_hoja(pi, impresora, pdfs, monkeypatch):
    """Antes de la primera hoja la espera es por otra cosa (Simón, o el documento anterior): el tope sigue siendo
    espera_impresora_max_s, con o sin copias, y no sale nada."""
    monkeypatch.setattr(cola_ipp, "SEG_POR_COPIA", 0.4)
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=0.6))
    pdfs.rutas["a"] = hacer_pdf(2, "A")
    impresora.trabajo_ajeno(1.5)

    async def prueba():
        async with cliente(pi.app) as c:
            t0 = time.monotonic()
            r = await documento(c, pdfs.url("a"), "A", copies=4)
            return r, time.monotonic() - t0

    r, t = correr(prueba())
    assert detalle(r) == ("ocupada_agotada", 2, 0, 1, False)
    assert impresora_de(r) == ("ocupada", [])
    assert t < 1.2, t
    assert impresora.pedidos == []


# ── Al detener el servicio: servicio_detenido ───────────────────────────────

def test_lo_que_queda_al_detener_el_servicio_responde_servicio_detenido(pi, impresora, pdfs):
    """Al apagar, lo que no se mandó responde servicio_detenido con resultado_desconocido false: el documento en curso que
    esperaba papel y el que esperaba su turno. Antes decía impresora_no_responde, como si la Brother no contestara."""
    impresora.detenida = ["media-empty-error"]
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=10.0))
    pdfs.rutas.update(a=hacer_pdf(2, "A"), b=hacer_pdf(1, "B"))

    async def prueba():
        async with cliente(pi.app) as c:
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            await asyncio.sleep(0.05)
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B"))
            await asyncio.sleep(0.4)  # A espera el papel y B su turno
            durante = pi.colas.estado()
            await pi.colas.drenar(0.2)
            return durante, await ta, await tb

    durante, ra, rb = correr(prueba())
    assert durante == {"brother": {"en_curso": True, "esperando": 1}}
    for r, total in ((ra, 2), (rb, 1)):
        assert r.status_code == 503
        assert detalle(r) == ("servicio_detenido", total, 0, None, False)
        assert r.json()["detail"]["mensaje"] == "El servicio se detuvo antes de mandar el documento a la impresora"
        assert impresora_de(r) == (None, [])
    assert impresora.pedidos == []


# ── Que nada se pierda ni se repita ─────────────────────────────────────────

def test_mezcla_nada_se_pierde_ni_se_repite(pi, impresora, pdfs):
    """Varios documentos a la vez, con y sin plazo, Simón imprimiendo entre medio, la Brother sin papel un rato y alguien que
    cuelga. Al final, cada documento salió entero y una sola vez, sin hojas de otro entre las suyas, o respondió que no salió y
    no hay ni una hoja suya, o dijo exactamente cuántas hojas alcanzó a mandar."""
    rnd = random.Random(20261201)
    impresora.segundos_por_hoja = 0.25
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", espera_impresora_max_s=1.0))
    docs = []
    for i in range(1, 10):
        nombre = f"D{i}"
        paginas = rnd.randint(1, 3)
        pdfs.rutas[nombre] = hacer_pdf(paginas, nombre)
        docs.append((nombre, paginas, rnd.choice([None, None, 1, 2])))

    async def prueba():
        async with cliente(pi.app) as c:
            tareas = {}
            for k, (nombre, paginas, plazo) in enumerate(docs):
                tareas[nombre] = asyncio.create_task(documento(c, pdfs.url(nombre), nombre, espera_max_s=plazo))
                if k == 2:
                    impresora.trabajo_ajeno(0.8)  # Simón
                if k == 5:
                    impresora.detenida = ["media-empty-error"]  # más de lo que se espera a la impresora (1 s)
                    asyncio.get_running_loop().call_later(1.4, impresora.detenida.clear)
                await asyncio.sleep(rnd.uniform(0.02, 0.15))
            colgado = docs[4][0]
            tareas[colgado].cancel()
            resultados = {}
            for nombre, t in tareas.items():
                try:
                    resultados[nombre] = await t
                except asyncio.CancelledError:
                    resultados[nombre] = None
            await esperar_vacia(pi.colas, 20)
            return resultados, colgado

    resultados, colgado = correr(prueba(), tope=40)
    paginas_de = {n: p for n, p, _ in docs}
    plazo_de = {n: x for n, _, x in docs}
    aceptados = [(p["usuario"], p["job_name"]) for p in impresora.aceptados]
    # ninguna hoja aceptada dos veces
    assert len(aceptados) == len(set(aceptados)), aceptados
    # las hojas de cada documento, juntas y en orden
    usuarios = [u for u, _ in aceptados]
    for nombre in paginas_de:
        idx = [i for i, u in enumerate(usuarios) if u == nombre]
        if idx:
            assert idx == list(range(idx[0], idx[0] + len(idx))), (nombre, usuarios)
            assert [aceptados[i][1] for i in idx] == [f"dashboard-brother-p{k}" for k in range(1, len(idx) + 1)]
    resumen = {}
    for nombre, r in resultados.items():
        salieron = usuarios.count(nombre)
        if r is None:  # colgó: sin plazo sale igual, completo; con plazo, completo o nada
            assert nombre == colgado
            assert salieron == paginas_de[nombre] if plazo_de[nombre] is None else salieron in (0, paginas_de[nombre])
            resumen[nombre] = f"colgó, {salieron}"
            continue
        if r.status_code == 200:
            assert salieron == paginas_de[nombre] == r.json()["pages"], (nombre, salieron)
            resumen[nombre] = "200"
        else:
            assert r.status_code == 503, r.text
            codigo, total, enviadas, _, desconocido = detalle(r)
            assert enviadas == salieron, (nombre, r.json())
            if not desconocido:
                assert salieron == 0 and all(p["usuario"] != nombre for p in impresora.pedidos), nombre
            resumen[nombre] = f"503 {codigo} {desconocido}"
    print(resumen)
    assert any(v == "200" for v in resumen.values()), resumen
    assert any(v.startswith("503 ocupada_agotada False") for v in resumen.values()), resumen
