"""PWG Raster en Python puro: ida y vuelta con un lector propio y, donde está libcups (macOS), igual byte a byte al de libcups."""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import random
import struct
import tempfile

import pytest
from PIL import Image, ImageDraw

from app import pwg_raster as P
from falsos import hacer_pdf


def decodificar(stream: bytes) -> list[tuple[int, int, int, bytes]]:
    """Lector de PWG Raster para las pruebas: [(ancho, alto, bytes por píxel, píxeles)] por página."""
    assert stream[:4] == b"RaS2"
    i, paginas = 4, []
    while i < len(stream):
        cab = stream[i:i + 1796]
        i += 1796
        assert cab[:10] == b"PwgRaster\x00"
        w, h = struct.unpack_from(">II", cab, 372)
        bpp = struct.unpack_from(">I", cab, 388)[0] // 8
        bpl = struct.unpack_from(">I", cab, 392)[0]
        assert bpl == w * bpp
        lineas, y = [], 0
        while y < h:
            rep = stream[i] + 1
            i += 1
            linea = bytearray()
            while len(linea) < bpl:
                c = stream[i]
                i += 1
                if c == 128:
                    linea += b"\xff" * (bpl - len(linea))
                elif c > 128:
                    n = (257 - c) * bpp
                    linea += stream[i:i + n]
                    i += n
                else:
                    linea += stream[i:i + bpp] * (c + 1)
                    i += bpp
            assert len(linea) == bpl, (y, len(linea), bpl)
            lineas += [bytes(linea)] * rep
            y += rep
        assert y == h
        paginas.append((w, h, bpp, b"".join(lineas)))
    return paginas


def pagina_de_prueba(semilla: int, modo: str) -> Image.Image:
    """Texto, bloques de color, una franja de ruido (literales largos), un degradado y píxeles sueltos en los bordes."""
    rnd = random.Random(semilla)
    (w, h), _ = P.medidas()
    im = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(im)
    for _ in range(150):
        d.text((rnd.randrange(w - 200), rnd.randrange(h - 20)), f"Albaran {rnd.randrange(99999)}", fill=(0, 0, 0))
    for _ in range(20):
        x, y = rnd.randrange(w - 300), rnd.randrange(h - 300)
        d.rectangle([x, y, x + rnd.randrange(1, 300), y + rnd.randrange(1, 300)],
                    fill=(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    ruido = Image.frombytes("RGB", (w, 30), bytes(rnd.randrange(256) for _ in range(w * 30 * 3)))
    im.paste(ruido, (0, 100))
    im.paste(Image.linear_gradient("L").resize((w, 4)).convert("RGB"), (0, 200))
    im.putpixel((0, 0), (0, 0, 0))
    im.putpixel((w - 1, h - 1), (0, 0, 0))
    im.putpixel((w - 2, h - 1), (1, 2, 3))
    return im.convert(modo)


# ── Sin libcups ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bpp", [1, 3])
def test_tramos_en_los_bordes(bpp):
    px = [bytes([i % 7] * bpp) for i in range(1000)]
    casos = [
        [px[1]] * 129,                          # 128 + 1 que sobra
        [px[1]] * 256 + [px[2]],                # dos tramos llenos y un suelto al final
        [px[1]] * 257,
        px[:128],                               # 128 literales justos
        px[:129],                               # 128 literales y uno suelto
        px[:3] + [px[4]] * 5 + px[5:7],         # literales, tramo, literales al final
        [px[1]],                                # un píxel
        [px[1], px[2]],                         # dos literales
        [px[1]] * 129 + px[2:5] + [px[6]] * 2,  # lo que sobra abre los literales que siguen
    ]
    for pix in casos:
        linea = b"".join(pix)
        cod = P.codificar_linea(linea, bpp)
        out, i = bytearray(), 0
        while len(out) < len(linea):
            c = cod[i]
            i += 1
            if c > 128:
                out += cod[i:i + (257 - c) * bpp]
                i += (257 - c) * bpp
            else:
                out += cod[i:i + bpp] * (c + 1)
                i += bpp
        assert bytes(out) == linea and i == len(cod), pix[:3]


@pytest.mark.parametrize("tipo,modo", [("srgb_8", "RGB"), ("sgray_8", "L")])
def test_ida_y_vuelta(tipo, modo):
    imgs = [pagina_de_prueba(1, modo), pagina_de_prueba(2, modo)]
    flujo = P.desde_imagenes(imgs, tipo=tipo, copias=2)
    paginas = decodificar(flujo)
    assert len(paginas) == 4
    for (w, h, bpp, datos), im in zip(paginas, imgs + imgs):
        assert (w, h) == P.medidas()[0] == (2480, 3507)
        assert bpp == (3 if tipo == "srgb_8" else 1)
        assert datos == im.tobytes()
    cab = flujo[4:4 + 1796]
    assert struct.unpack_from(">I", cab, 452)[0] == 4                       # TotalPageCount
    assert cab[1732:1732 + 16] == b"iso_a4_210x297mm"


def test_desde_pdf_encaja_cada_pagina_en_a4():
    flujo = P.desde_pdf(hacer_pdf(2, "X"), 2, tipo="sgray_8")
    paginas = decodificar(flujo)
    assert len(paginas) == 2
    for w, h, bpp, datos in paginas:
        im = Image.frombytes("L", (w, h), datos)
        caja = Image.eval(im, lambda v: 255 - v).getbbox()   # lo que no es blanco
        assert caja is not None
        x0, y0, x1, y1 = caja
        # el recuadro del PDF va a 40 pt del borde: a 300 dpi, unos 166 px
        assert 150 < x0 < 185 and 150 < y0 < 185, caja


def test_desde_pdf_apaisado_se_gira():
    flujo = P.desde_pdf(hacer_pdf(1, "X", apaisado=True), 1, tipo="sgray_8")
    (w, h, _, datos), = decodificar(flujo)
    assert (w, h) == (2480, 3507)
    im = Image.frombytes("L", (w, h), datos)
    assert Image.eval(im, lambda v: 255 - v).getbbox() is not None


# ── Contra libcups ──────────────────────────────────────────────────────────

def _libcups():
    for nombre in ("/usr/lib/libcups.2.dylib", ctypes.util.find_library("cups")):
        if not nombre:
            continue
        try:
            lib = ctypes.CDLL(nombre)
            lib.cupsRasterInitPWGHeader  # noqa: B018
            return lib
        except (OSError, AttributeError):
            continue
    return None


LIBCUPS = _libcups()
con_libcups = pytest.mark.skipif(LIBCUPS is None, reason="libcups no está en este computador")


def _cups_escribir(imgs: list[Image.Image], tipo: str) -> bytes:
    lib = LIBCUPS
    lib.pwgMediaForPWG.restype = ctypes.c_void_p
    lib.pwgMediaForPWG.argtypes = [ctypes.c_char_p]
    lib.cupsRasterInitPWGHeader.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int,
                                            ctypes.c_char_p, ctypes.c_char_p]
    lib.cupsRasterOpen.restype = ctypes.c_void_p
    lib.cupsRasterOpen.argtypes = [ctypes.c_int, ctypes.c_int]
    lib.cupsRasterWriteHeader2.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.cupsRasterWritePixels.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint]
    lib.cupsRasterClose.argtypes = [ctypes.c_void_p]
    h = ctypes.create_string_buffer(1796)
    assert lib.cupsRasterInitPWGHeader(h, lib.pwgMediaForPWG(b"iso_a4_210x297mm"), tipo.encode(), 300, 300,
                                       b"one-sided", b"normal")
    struct.pack_into("=I", h, 452, len(imgs))  # TotalPageCount
    bpl, alto = struct.unpack_from("=I", h, 392)[0], struct.unpack_from("=I", h, 376)[0]
    fd, ruta = tempfile.mkstemp()
    try:
        r = lib.cupsRasterOpen(fd, 3)  # CUPS_RASTER_WRITE_PWG
        for im in imgs:
            assert lib.cupsRasterWriteHeader2(r, h)
            datos = im.tobytes()
            for y in range(alto):
                lib.cupsRasterWritePixels(r, datos[y * bpl:(y + 1) * bpl], bpl)
        lib.cupsRasterClose(r)
        with open(ruta, "rb") as f:
            return f.read()
    finally:
        os.close(fd)
        os.unlink(ruta)


def _cups_leer(flujo: bytes) -> list[bytes]:
    lib = LIBCUPS
    lib.cupsRasterOpen.restype = ctypes.c_void_p
    lib.cupsRasterOpen.argtypes = [ctypes.c_int, ctypes.c_int]
    lib.cupsRasterReadHeader2.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.cupsRasterReadPixels.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint]
    lib.cupsRasterReadPixels.restype = ctypes.c_uint
    lib.cupsRasterClose.argtypes = [ctypes.c_void_p]
    fd, ruta = tempfile.mkstemp()
    try:
        os.write(fd, flujo)
        os.lseek(fd, 0, 0)
        r = lib.cupsRasterOpen(fd, 0)  # CUPS_RASTER_READ
        h = ctypes.create_string_buffer(1796)
        paginas = []
        while lib.cupsRasterReadHeader2(r, h):
            bpl, alto = struct.unpack_from("=I", h, 392)[0], struct.unpack_from("=I", h, 376)[0]
            buf = ctypes.create_string_buffer(bpl)
            lineas = []
            for _ in range(alto):
                assert lib.cupsRasterReadPixels(r, buf, bpl) == bpl
                lineas.append(buf.raw)
            paginas.append(b"".join(lineas))
        lib.cupsRasterClose(r)
        return paginas
    finally:
        os.close(fd)
        os.unlink(ruta)


@con_libcups
@pytest.mark.parametrize("tipo,modo", [("srgb_8", "RGB"), ("sgray_8", "L")])
def test_igual_byte_a_byte_al_de_libcups(tipo, modo):
    imgs = [pagina_de_prueba(3, modo), pagina_de_prueba(4, modo)]
    assert P.desde_imagenes(imgs, tipo=tipo) == _cups_escribir(imgs, tipo)


@con_libcups
@pytest.mark.parametrize("tipo,modo", [("srgb_8", "RGB"), ("sgray_8", "L")])
def test_libcups_lee_lo_que_escribimos(tipo, modo):
    imgs = [pagina_de_prueba(5, modo), pagina_de_prueba(6, modo)]
    assert _cups_leer(P.desde_imagenes(imgs, tipo=tipo)) == [im.tobytes() for im in imgs]


@con_libcups
def test_libcups_lee_un_pdf_convertido():
    flujo = P.desde_pdf(hacer_pdf(3, "Z"), 3, tipo="srgb_8", copias=2)
    assert [len(p) for p in _cups_leer(flujo)] == [2480 * 3 * 3507] * 6
