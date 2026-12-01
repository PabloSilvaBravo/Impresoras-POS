"""La cola de /document (1-dic-2026), contra una impresora IPP falsa que se porta como la Brother medida en la tienda."""

from __future__ import annotations

import asyncio
import logging
import struct
import threading
import time

from app import ipp_client
from falsos import (ImpresoraFalsa, brother, cliente, documento, esperar_vacia, hacer_pdf, puerto_libre)

CLAVES_DETALLE = ["codigo", "paginas_total", "paginas_enviadas", "pagina_fallida", "resultado_desconocido", "mensaje",
                  "estado_impresora", "razones"]


def correr(coro):
    return asyncio.run(coro)


# ── Orden y turnos ──────────────────────────────────────────────────────────

def test_documentos_simultaneos_salen_en_orden_sin_intercalarse(pi, impresora, pdfs):
    impresora.segundos_por_hoja = 0.15
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas.update(a=hacer_pdf(2, "A"), b=hacer_pdf(1, "B"), c=hacer_pdf(3, "C"))

    async def prueba():
        async with cliente(pi.app) as c:
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            await asyncio.sleep(0.02)
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B"))
            await asyncio.sleep(0.02)
            tc = asyncio.create_task(documento(c, pdfs.url("c"), "C"))
            return await asyncio.gather(ta, tb, tc)

    ra, rb, rc = correr(prueba())
    assert [r.status_code for r in (ra, rb, rc)] == [200, 200, 200]
    assert impresora.orden() == [
        "A:dashboard-brother-p1", "A:dashboard-brother-p2",
        "B:dashboard-brother-p1",
        "C:dashboard-brother-p1", "C:dashboard-brother-p2", "C:dashboard-brother-p3",
    ]
    ea, eb, ec = (r.json()["espera_cola_s"] for r in (ra, rb, rc))
    assert ea < 0.1 < eb < ec, (ea, eb, ec)
    assert [r.json()["pages"] for r in (ra, rb, rc)] == [2, 1, 3]
    assert all(r.json()["reintentos"] == 0 for r in (ra, rb, rc))
    assert all(p["accion"] == "ok" for p in impresora.pedidos)  # nada repetido ni rechazado


def test_el_turno_se_suelta_recien_con_la_ultima_hoja_aceptada(pi, impresora, pdfs):
    """La segunda hoja de A queda esperando su respuesta mientras la Brother imprime la primera: B no puede colarse entre medio."""
    impresora.segundos_por_hoja = 0.3
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas.update(a=hacer_pdf(2, "A"), b=hacer_pdf(1, "B"))

    async def prueba():
        async with cliente(pi.app) as c:
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            await asyncio.sleep(0.15)  # A ya mandó su hoja 1 y espera la respuesta de la 2
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B"))
            return await asyncio.gather(ta, tb)

    ra, rb = correr(prueba())
    assert (ra.status_code, rb.status_code) == (200, 200)
    assert impresora.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2", "B:dashboard-brother-p1"]
    # B partió recién cuando la Brother aceptó la hoja 2 de A, que estuvo esperando a que saliera la 1
    t_a2 = impresora.aceptados[1]["t"]
    t_b1 = impresora.aceptados[2]["t"]
    assert t_b1 >= t_a2


def test_quien_cuelga_a_mitad_de_la_cola_igual_sale_completo(pi, impresora, pdfs, caplog):
    impresora.segundos_por_hoja = 0.2
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas.update(a=hacer_pdf(3, "A"), b=hacer_pdf(2, "B"), c=hacer_pdf(1, "C"))
    caplog.set_level(logging.INFO, logger="app.cola_ipp")

    async def prueba():
        async with cliente(pi.app) as c:
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            await asyncio.sleep(0.05)
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B"))
            await asyncio.sleep(0.05)
            tc = asyncio.create_task(documento(c, pdfs.url("c"), "C"))
            await asyncio.sleep(0.25)
            ta.cancel()  # A cuelga con su hoja 2 esperando respuesta
            tb.cancel()  # B cuelga esperando su turno
            rc = await tc
            await esperar_vacia(pi.colas)
            return rc, ta, tb

    rc, ta, tb = correr(prueba())
    assert ta.cancelled() and tb.cancelled()
    assert rc.status_code == 200
    assert impresora.orden() == [
        "A:dashboard-brother-p1", "A:dashboard-brother-p2", "A:dashboard-brother-p3",
        "B:dashboard-brother-p1", "B:dashboard-brother-p2",
        "C:dashboard-brother-p1",
    ]
    assert len(impresora.pedidos) == 6  # ni una hoja repetida
    assert sum("colgó" in r.getMessage() for r in caplog.records) == 2


def test_drenar_al_apagar_termina_lo_que_quedo_en_la_cola(pi, impresora, pdfs):
    impresora.segundos_por_hoja = 0.2
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas.update(a=hacer_pdf(2, "A"), b=hacer_pdf(1, "B"))

    async def prueba():
        async with cliente(pi.app) as c:
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B"))
            await asyncio.sleep(0.1)
            ta.cancel()
            tb.cancel()
            await asyncio.sleep(0)
            await pi.colas.drenar(5.0)
            return pi.colas.estado()

    estado = correr(prueba())
    assert impresora.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2", "B:dashboard-brother-p1"]
    assert estado == {"brother": {"en_curso": False, "esperando": 0}}


# ── Reintentos ──────────────────────────────────────────────────────────────

def test_ocupada_y_luego_acepta_sin_duplicar(pi, impresora, pdfs, caplog):
    impresora.guion = ["ocupada", "ocupada", "ok"]
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas["a"] = hacer_pdf(1, "A")
    caplog.set_level(logging.INFO, logger="app.cola_ipp")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert r.json()["reintentos"] == 2
    assert [p["accion"] for p in impresora.pedidos] == ["ocupada", "ocupada", "ok"]
    assert len(impresora.aceptados) == 1
    assert sum("reintento en" in m.getMessage() for m in caplog.records) == 2


def test_conexion_rechazada_dos_veces_y_luego_abre(pi, pdfs, monkeypatch):
    """Desde el contrato v2 la consulta de estado es la que no conecta: se espera sin mandar nada y la hoja sale una vez. Desde el
    1-dic-2026 eso vale hasta 2 consultas seguidas sin conexión antes de la primera hoja: la tercera ya es impresora_no_responde."""
    puerto = puerto_libre()
    pi.usar(brother(f"ipp://127.0.0.1:{puerto}/ipp/print", ipp_format="image/jpeg", espera_impresora_max_s=3.0))
    pdfs.rutas["a"] = hacer_pdf(2, "A")
    caja: dict = {}
    rechazadas = []
    original = ipp_client.estado_impresora

    async def estado(uri, **kw):
        try:
            return await original(uri, **kw)
        except ipp_client.IPPSinConexion:
            rechazadas.append(time.monotonic())
            if len(rechazadas) == 2:  # la Brother termina de partir justo después de la segunda
                caja["imp"] = ImpresoraFalsa(puerto=puerto)
            raise

    monkeypatch.setattr(ipp_client, "estado_impresora", estado)

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    imp = caja["imp"]
    try:
        assert r.status_code == 200, r.text
        assert len(rechazadas) == 2
        assert r.json()["reintentos"] == 0
        assert r.json()["espera_impresora_s"] > 0  # esperó las consultas que no conectaban
        assert imp.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2"]
        assert len(imp.pedidos) == 2
    finally:
        imp.cerrar()


def test_sin_consulta_de_estado_la_conexion_rechazada_se_reintenta_como_antes(pi, pdfs):
    """espera_impresora_max_s 0: sin consulta; el reintento por conexión que no se abrió sigue como estaba."""
    puerto = puerto_libre()
    pi.usar(brother(f"ipp://127.0.0.1:{puerto}/ipp/print", ipp_format="image/jpeg", ipp_busy_retry_s=3.0,
                    espera_impresora_max_s=0))
    pdfs.rutas["a"] = hacer_pdf(2, "A")
    caja: dict = {}
    abrir = threading.Timer(0.25, lambda: caja.setdefault("imp", ImpresoraFalsa(puerto=puerto)))
    abrir.start()

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    try:
        r = correr(prueba())
    finally:
        abrir.join()
    imp = caja["imp"]
    try:
        assert r.status_code == 200, r.text
        assert r.json()["reintentos"] >= 1
        assert r.json()["espera_impresora_s"] == 0
        assert imp.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2"]
        assert len(imp.pedidos) == 2 and imp.consultas == []
    finally:
        imp.cerrar()


def test_ocupada_todo_el_rato_responde_503_sin_haber_mandado_nada(pi, impresora, pdfs):
    impresora.por_defecto = "ocupada"
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", ipp_busy_retry_s=0.4))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    t0 = time.monotonic()
    r = correr(prueba())
    assert r.status_code == 503
    d = r.json()["detail"]
    assert list(d) == CLAVES_DETALLE
    assert d["codigo"] == "ocupada_agotada"
    assert (d["paginas_total"], d["paginas_enviadas"], d["pagina_fallida"], d["resultado_desconocido"]) == (1, 0, 1, False)
    assert "ocupada" in d["mensaje"]
    assert (d["estado_impresora"], d["razones"]) == ("ocupada", [])  # contestó 0x0507 a cada trabajo
    assert impresora.aceptados == [] and len(impresora.pedidos) >= 3
    assert time.monotonic() - t0 < 3


def test_ocupada_en_la_segunda_hoja_dice_que_salio_la_primera(pi, impresora, pdfs):
    impresora.guion = ["ok"]
    impresora.por_defecto = "ocupada"
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", ipp_busy_retry_s=0.3))
    pdfs.rutas["a"] = hacer_pdf(3, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 503
    d = r.json()["detail"]
    assert (d["codigo"], d["paginas_total"], d["paginas_enviadas"], d["pagina_fallida"], d["resultado_desconocido"]) == \
        ("ocupada_agotada", 3, 1, 2, True)
    assert impresora.orden() == ["A:dashboard-brother-p1"]
    assert all(p["job_name"] != "dashboard-brother-p3" for p in impresora.pedidos)  # la hoja 3 ni se intentó


def test_impresora_apagada_responde_503_impresora_no_responde(pi, pdfs):
    pi.usar(brother(f"ipp://127.0.0.1:{puerto_libre()}/ipp/print", ipp_format="image/jpeg", ipp_busy_retry_s=0.3))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 503
    d = r.json()["detail"]
    assert list(d) == CLAVES_DETALLE
    assert (d["codigo"], d["paginas_enviadas"], d["pagina_fallida"], d["resultado_desconocido"]) == \
        ("impresora_no_responde", 0, 1, False)
    assert (d["estado_impresora"], d["razones"]) == (None, [])  # los campos de la impresora son solo de ocupada_agotada


def test_sin_respuesta_tras_mandar_datos_no_se_repite(pi, impresora, pdfs):
    """Contrato v2: la Brother recibió la hoja y no contestó en ipp_timeout_s: sin_respuesta, siempre resultado_desconocido."""
    impresora.guion = [("colgar", 1.0)]
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg", ipp_timeout_s=0.3, ipp_busy_retry_s=5.0))
    pdfs.rutas["a"] = hacer_pdf(2, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A", espera_max_s=30)

    r = correr(prueba())
    assert r.status_code == 503
    d = r.json()["detail"]
    assert list(d) == CLAVES_DETALLE
    assert (d["codigo"], d["paginas_total"], d["paginas_enviadas"], d["pagina_fallida"], d["resultado_desconocido"]) == \
        ("sin_respuesta", 2, 0, 1, True)
    assert "puede haber salido" in d["mensaje"]
    assert len(impresora.pedidos) == 1  # ni la hoja 1 se repitió ni la 2 se mandó


def test_rechazo_de_la_impresora_no_se_repite(pi, impresora, pdfs):
    impresora.guion = ["error"]
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 503
    d = r.json()["detail"]
    assert (d["codigo"], d["pagina_fallida"], d["resultado_desconocido"]) == ("pagina_fallida", 1, False)
    assert "0x0411" in d["mensaje"]
    assert len(impresora.pedidos) == 1


# ── Bajada y conversión ─────────────────────────────────────────────────────

def test_bajada_fallida_responde_altiro_sin_esperar_turno(pi, impresora, pdfs, caplog):
    impresora.segundos_por_hoja = 0.4
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas.update(a=hacer_pdf(3, "A"), html=(200, b"<!DOCTYPE html><p>login</p>", "text/html"))
    caplog.set_level(logging.INFO)

    async def prueba():
        async with cliente(pi.app) as c:
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            await asyncio.sleep(0.05)
            t0 = time.monotonic()
            r404 = await documento(c, pdfs.url("no-existe"), "B")
            rhtml = await documento(c, pdfs.url("html"), "C")
            demora = time.monotonic() - t0
            return await ta, r404, rhtml, demora

    ra, r404, rhtml, demora = correr(prueba())
    assert ra.status_code == 200
    assert demora < 0.5, demora  # no esperó las 3 hojas de A (1,2 s)
    for r in (r404, rhtml):
        assert r.status_code == 503
        d = r.json()["detail"]
        assert list(d) == CLAVES_DETALLE
        assert (d["codigo"], d["paginas_enviadas"], d["pagina_fallida"], d["resultado_desconocido"]) == \
            ("bajada_fallida", 0, None, False)
    assert "HTTP 404" in r404.json()["detail"]["mensaje"]
    assert "no devolvió un PDF" in rhtml.json()["detail"]["mensaje"]
    assert impresora.orden() == ["A:dashboard-brother-p1", "A:dashboard-brother-p2", "A:dashboard-brother-p3"]
    # el registro dice por qué falló, y nunca el enlace con su firma
    texto = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("app."))
    assert "FALLA bajada_fallida" in texto
    # 1-dic-2026: tampoco la línea propia de httpx, que anotaba el enlace completo con su llave en INFO
    todo = "\n".join(f"{r.name} {r.getMessage()}" for r in caplog.records)
    assert "SECRETO123" not in todo, [m for m in todo.splitlines() if "SECRETO123" in m][:2]


def test_pdf_roto_es_conversion_fallida(pi, impresora, pdfs):
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas["roto"] = b"%PDF-1.4\nesto no es un PDF de verdad\n"

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("roto"), "A")

    r = correr(prueba())
    assert r.status_code == 503
    d = r.json()["detail"]
    assert (d["codigo"], d["paginas_enviadas"], d["resultado_desconocido"]) == ("conversion_fallida", 0, False)
    assert impresora.pedidos == []


# ── Formatos ────────────────────────────────────────────────────────────────

def test_auto_hace_la_cascada_de_siempre(pi, impresora, pdfs):
    impresora.rechaza = {"application/pdf", "application/postscript"}
    pi.usar(brother(impresora.uri))  # sin ipp_format: como antes
    pdfs.rutas["a"] = hacer_pdf(2, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A", copies=2)

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert [(p["formato"], p["job_name"], p["accion"]) for p in impresora.pedidos] == [
        ("application/pdf", "dashboard-brother", "formato"),
        ("application/postscript", "dashboard-brother", "formato"),
        ("image/jpeg", "dashboard-brother-p1", "ok"),
        ("image/jpeg", "dashboard-brother-p2", "ok"),
    ]
    assert all(p["copies"] == 2 for p in impresora.pedidos)
    j = r.json()
    for clave in ("status", "ipp_status", "ipp_reason", "bytes", "copies", "format", "converted_from", "pages",
                  "espera_cola_s", "reintentos"):
        assert clave in j, clave
    assert (j["status"], j["format"], j["converted_from"], j["pages"], j["copies"]) == \
        ("printed", "image/jpeg", "application/pdf", 2, 2)
    assert impresora.pedidos[2]["datos"][:3] == b"\xff\xd8\xff"  # JPEG


def test_auto_con_impresora_que_acepta_pdf_lo_manda_entero(pi, impresora, pdfs):
    pi.usar(brother(impresora.uri))
    pdfs.rutas["a"] = pdf = hacer_pdf(2, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200
    assert r.json()["format"] == "application/pdf"
    assert [p["formato"] for p in impresora.pedidos] == ["application/pdf"]
    assert impresora.pedidos[0]["datos"] == pdf


def test_jpeg_directo_no_prueba_pdf_ni_postscript(pi, impresora, pdfs):
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas["a"] = hacer_pdf(2, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200
    assert [p["formato"] for p in impresora.pedidos] == ["image/jpeg", "image/jpeg"]
    assert r.json()["format"] == "image/jpeg"


def test_pwg_raster_manda_el_documento_entero_en_un_solo_trabajo(pi, impresora, pdfs):
    pi.usar(brother(impresora.uri, ipp_format="image/pwg-raster", ipp_pwg_type="sgray_8"))
    pdfs.rutas["a"] = hacer_pdf(3, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A", copies=2)

    r = correr(prueba())
    assert r.status_code == 200, r.text
    assert len(impresora.pedidos) == 1
    p = impresora.pedidos[0]
    assert (p["formato"], p["job_name"], p["copies"]) == ("image/pwg-raster", "dashboard-brother", 1)
    datos = p["datos"]
    assert datos[:4] == b"RaS2"
    # 3 páginas x 2 copias = 6 encabezados PwgRaster, cada uno con TotalPageCount 6 y gris (ColorSpace 18)
    assert datos.count(b"PwgRaster\x00") == 6
    cab = datos[4:4 + 1796]
    assert struct.unpack_from(">I", cab, 452)[0] == 6 and struct.unpack_from(">I", cab, 400)[0] == 18
    j = r.json()
    assert (j["format"], j["pages"], j["copies"], j["converted_from"]) == ("image/pwg-raster", 3, 2, "application/pdf")


def test_formato_desconocido_en_printers_yml_vuelve_a_auto(pi, impresora, pdfs, caplog):
    impresora.rechaza = {"application/pdf", "application/postscript"}
    pi.usar(brother(impresora.uri, ipp_format="image/urf"))
    pdfs.rutas["a"] = hacer_pdf(1, "A")

    async def prueba():
        async with cliente(pi.app) as c:
            return await documento(c, pdfs.url("a"), "A")

    r = correr(prueba())
    assert r.status_code == 200
    assert [p["formato"] for p in impresora.pedidos] == ["application/pdf", "application/postscript", "image/jpeg"]
    assert any("ipp_format 'image/urf'" in m.getMessage() for m in caplog.records)


# ── Lo de siempre ───────────────────────────────────────────────────────────

def test_impresora_inexistente_o_no_ipp_como_antes(pi, impresora, tmp_path):
    from app.config import PrinterConfig

    pi.usar(brother(impresora.uri), PrinterConfig(id="termica", name="t", device=str(tmp_path / "lp0"), protocol="tspl"))

    async def prueba():
        async with cliente(pi.app) as c:
            return (await documento(c, "http://x/a.pdf", "A", printer="nada"),
                    await documento(c, "http://x/a.pdf", "A", printer="termica"))

    r404, r422 = correr(prueba())
    assert r404.status_code == 404
    assert r422.status_code == 422
    assert impresora.pedidos == []


def test_health_muestra_las_colas(pi, impresora, pdfs):
    impresora.segundos_por_hoja = 0.3
    pi.usar(brother(impresora.uri, ipp_format="image/jpeg"))
    pdfs.rutas.update(a=hacer_pdf(2, "A"), b=hacer_pdf(1, "B"))

    async def prueba():
        async with cliente(pi.app) as c:
            antes = (await c.get("/health")).json()
            ta = asyncio.create_task(documento(c, pdfs.url("a"), "A"))
            tb = asyncio.create_task(documento(c, pdfs.url("b"), "B"))
            await asyncio.sleep(0.2)
            durante = (await c.get("/health")).json()
            await asyncio.gather(ta, tb)
            despues = (await c.get("/health")).json()
            return antes, durante, despues

    antes, durante, despues = correr(prueba())
    assert antes["ok"] is True and antes["colas"] == {}
    assert durante["colas"] == {"brother": {"en_curso": True, "esperando": 1}}
    assert despues["colas"] == {"brother": {"en_curso": False, "esperando": 0}}
