"""PWG Raster (image/pwg-raster, PWG 5102.4) de un PDF, en Python puro (1-dic-2026).

Sirve para mandar un documento de varias hojas como UN solo trabajo IPP a una impresora que no acepta PDF: así nada que mande otro
computador se mete entre sus hojas. La Brother DCP-T720DW acepta image/pwg-raster en sgray_8 y srgb_8, a 300 y 600 dpi, y un solo
documento por trabajo (Get-Printer-Attributes del 1-dic-2026). Un PWG Raster de varias páginas es un solo documento.

Cada página se dibuja con pdftoppm (pdf2image, poppler-utils, que ya están en la imagen) a 300 dpi, se encaja en A4 y se comprime con
el esquema de PWG Raster: por línea, un byte de repetición de línea (0 a 255: la línea vale 1 a 256 veces) y luego tramos de píxeles
(0 a 127: el píxel que sigue se repite n+1 veces; 129 a 255: siguen 257-n píxeles tal cual). El encabezado de 1796 bytes es el mismo
que escribe libcups (cupsRasterInitPWGHeader + cupsRasterWriteHeader2 en modo PWG, CUPS 2.3.4): las pruebas lo comparan byte a
byte y leen el resultado con el lector de libcups cuando está a mano (macOS).

No necesita nada nuevo en la imagen de Docker. Solo lo usa ipp_format: image/pwg-raster en colas_ipp de printers.yml, que viene apagado.
"""

from __future__ import annotations

import re
import struct

from PIL import Image

SYNC = b"RaS2"
LARGO_ENCABEZADO = 1796
DPI = 300
# Nombre PWG y medidas en centésimas de mm, como pwg_media_t de libcups.
A4 = ("iso_a4_210x297mm", 21000, 29700)
# tipo → (bytes por píxel, cupsColorSpace, cupsNumColors). CUPS_CSPACE_SW = 18 (gris sRGB), CUPS_CSPACE_SRGB = 19.
TIPOS = {"srgb_8": (3, 19, 3), "sgray_8": (1, 18, 1)}

_TRAMOS = {1: re.compile(rb"(.)\1*", re.S), 3: re.compile(rb"(...)\1*", re.S)}


def medidas(dpi: int = DPI, media: tuple = A4) -> tuple[tuple[int, int], tuple[int, int]]:
    """((ancho, alto) en píxeles, (ancho, alto) en puntos), con la misma aritmética entera de cupsRasterInitPWGHeader."""
    _, ancho, largo = media
    return (ancho * dpi // 2540, largo * dpi // 2540), (72 * ancho // 2540, 72 * largo // 2540)


def encabezado(tipo: str, *, dpi: int = DPI, media: tuple = A4, total_paginas: int = 0) -> bytes:
    """Los 1796 bytes del encabezado de cada página (big endian), iguales a los de libcups."""
    bpp, espacio, colores = TIPOS[tipo]
    (w, h), (pw, ph) = medidas(dpi, media)
    e = bytearray(LARGO_ENCABEZADO)
    nombre = media[0].encode("ascii")

    def u32(offset: int, valor: int) -> None:
        struct.pack_into(">I", e, offset, valor)

    e[0:9] = b"PwgRaster"
    u32(276, dpi)                # HWResolution (cruzado)
    u32(280, dpi)                # HWResolution (avance)
    u32(292, pw)                 # ImagingBoundingBox[2]: libcups lo llena con PageSize
    u32(296, ph)                 # ImagingBoundingBox[3]
    u32(352, pw)                 # PageSize, en puntos
    u32(356, ph)
    u32(372, w)                  # Width
    u32(376, h)                  # Height
    u32(384, 8)                  # BitsPerColor
    u32(388, 8 * bpp)            # BitsPerPixel
    u32(392, w * bpp)            # BytesPerLine
    u32(400, espacio)            # ColorSpace (ColorOrder 0 = chunky)
    u32(420, colores)            # NumColors
    u32(452, total_paginas)      # TotalPageCount (0 = no se sabe)
    u32(456, 1)                  # CrossFeedTransform
    u32(460, 1)                  # FeedTransform
    u32(480, 0xFFFFFF)           # AlternatePrimary: blanco
    e[1732:1732 + len(nombre)] = nombre   # PageSizeName
    return bytes(e)


def _literales(out: bytearray, pixeles: bytearray, n: int) -> None:
    if n == 1:
        out.append(0)            # un píxel suelto: repetido 1 vez
    else:
        out.append(257 - n)      # n de 2 a 128 píxeles tal cual
    out += pixeles


def codificar_linea(linea: bytes, bpp: int) -> bytes:
    """Los tramos de píxeles de una línea (sin el byte de repetición de línea)."""
    out = bytearray()
    lit = bytearray()
    n_lit = 0
    for m in _TRAMOS[bpp].finditer(linea):
        pixel = m.group(1)
        largo = (m.end() - m.start()) // bpp
        if largo == 1:
            lit += pixel
            n_lit += 1
            if n_lit == 128:
                _literales(out, lit, n_lit)
                lit, n_lit = bytearray(), 0
            continue
        if n_lit:
            _literales(out, lit, n_lit)
            lit, n_lit = bytearray(), 0
        while largo > 1:
            n = min(largo, 128)
            out.append(n - 1)
            out += pixel
            largo -= n
        if largo == 1:
            # Lo que sobra de un tramo de más de 128 abre el grupo de literales que sigue, como lo hace libcups (cups_raster_write):
            # así el resultado es igual byte a byte al de libcups.
            lit += pixel
            n_lit = 1
    if n_lit:
        _literales(out, lit, n_lit)
    return bytes(out)


def codificar_pagina(datos: bytes, bytes_por_linea: int, alto: int, bpp: int) -> bytes:
    """Una página entera (datos = alto líneas de bytes_por_linea), con las líneas iguales seguidas juntas (hasta 256)."""
    if len(datos) != bytes_por_linea * alto:
        raise ValueError(f"la página trae {len(datos)} bytes; se esperaban {bytes_por_linea * alto}")
    out = bytearray()
    cache: dict[bytes, bytes] = {}
    y = 0
    while y < alto:
        ini = y * bytes_por_linea
        linea = datos[ini:ini + bytes_por_linea]
        rep = 1
        while rep < 256 and y + rep < alto and datos[ini + rep * bytes_por_linea:ini + (rep + 1) * bytes_por_linea] == linea:
            rep += 1
        cod = cache.get(linea)
        if cod is None:
            cod = codificar_linea(linea, bpp)
            if len(cache) < 64:  # sobre todo la línea en blanco, que se repite en toda la página
                cache[linea] = cod
        out.append(rep - 1)
        out += cod
        y += rep
    return bytes(out)


def encajar(img: Image.Image, ancho: int, alto: int, modo: str) -> Image.Image:
    """La página centrada en un lienzo blanco de ancho x alto: apaisada se gira, y si no cabe se achica sin deformarla."""
    img = img.convert(modo)
    if img.width > img.height and ancho < alto:
        img = img.rotate(90, expand=True)
    if img.width > ancho + 2 or img.height > alto + 2:
        escala = min(ancho / img.width, alto / img.height)
        img = img.resize((max(1, round(img.width * escala)), max(1, round(img.height * escala))), Image.LANCZOS)
    lienzo = Image.new(modo, (ancho, alto), 255 if modo == "L" else (255, 255, 255))
    lienzo.paste(img, ((ancho - img.width) // 2, (alto - img.height) // 2))
    return lienzo


def desde_imagenes(paginas: list[Image.Image], *, tipo: str = "srgb_8", dpi: int = DPI, copias: int = 1) -> bytes:
    """Un PWG Raster con las páginas dadas, copias veces seguidas (1..N, 1..N: intercaladas)."""
    if tipo not in TIPOS:
        raise ValueError(f"tipo PWG desconocido: {tipo}")
    bpp = TIPOS[tipo][0]
    (w, h), _ = medidas(dpi)
    modo = "L" if bpp == 1 else "RGB"
    return _armar([codificar_pagina(encajar(p, w, h, modo).tobytes(), w * bpp, h, bpp) for p in paginas], tipo, dpi, copias)


class Cancelada(Exception):
    """Quien pidió la conversión ya no la espera (cancelado quedó marcado): se deja de dibujar entre una página y la siguiente."""


def desde_pdf(pdf: bytes, paginas: int, *, tipo: str = "srgb_8", dpi: int = DPI, copias: int = 1, timeout: float | None = None,
              cancelado=None) -> bytes:
    """El PDF entero como un PWG Raster A4, dibujado una página a la vez (la memoria no crece con el largo del PDF).

    timeout: tope de cada pdftoppm (pdf2image lo mata al vencer y lanza PDFPopplerTimeoutError). cancelado: un threading.Event; si
    queda marcado, se lanza Cancelada antes de la página siguiente (la cola dejó de esperar este documento)."""
    from pdf2image import convert_from_bytes

    if tipo not in TIPOS:
        raise ValueError(f"tipo PWG desconocido: {tipo}")
    bpp = TIPOS[tipo][0]
    (w, h), _ = medidas(dpi)
    modo = "L" if bpp == 1 else "RGB"
    cuerpos = []
    for i in range(1, paginas + 1):
        if cancelado is not None and cancelado.is_set():
            raise Cancelada(f"conversión cancelada antes de la página {i} de {paginas}")
        (img,) = convert_from_bytes(pdf, dpi=dpi, first_page=i, last_page=i, grayscale=(bpp == 1), timeout=timeout)
        cuerpos.append(codificar_pagina(encajar(img, w, h, modo).tobytes(), w * bpp, h, bpp))
        del img
    return _armar(cuerpos, tipo, dpi, copias)


def _armar(cuerpos: list[bytes], tipo: str, dpi: int, copias: int) -> bytes:
    cab = encabezado(tipo, dpi=dpi, total_paginas=len(cuerpos) * copias)
    out = bytearray(SYNC)
    for _ in range(copias):
        for cuerpo in cuerpos:
            out += cab
            out += cuerpo
    return bytes(out)
