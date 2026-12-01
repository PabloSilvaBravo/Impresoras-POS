"""El apagado de verdad (1-dic-2026): uvicorn arrancado con el CMD del Dockerfile, un SIGTERM como el de docker stop y la cola con
un documento a medias. Docker manda SIGKILL a los 100 s (stop_grace_period); todo tiene que terminar antes, sin cortar lo que cabe."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from falsos import ImpresoraFalsa, ServidorPDF, hacer_pdf, puerto_libre

API = Path(__file__).resolve().parents[1]


def cmd_del_dockerfile() -> list[str]:
    lineas = [x for x in (API / "Dockerfile").read_text().splitlines() if x.startswith("CMD ")]
    return json.loads(lineas[-1][4:])


def test_los_tiempos_de_apagado_caben_antes_del_sigkill():
    cmd = cmd_del_dockerfile()
    assert cmd[:2] == ["uvicorn", "app.main:app"]
    gracia = int(cmd[cmd.index("--timeout-graceful-shutdown") + 1])
    assert gracia == 90
    assert "stop_grace_period: 100s" in (API.parent / "docker-compose.yml").read_text()
    from app import main
    assert gracia < main.APAGADO_MAX_S == 95 < 100


@pytest.fixture
def servicio(tmp_path):
    """Arranca uvicorn con el CMD del Dockerfile (con otros números de espera) contra la impresora falsa."""
    procesos = []

    def arrancar(uri: str, *, gracia: int, apagado_s: float):
        puerto = puerto_libre()
        yml = tmp_path / "printers.yml"
        yml.write_text(
            "printers:\n"
            f"  - {{id: brother, name: Brother, model: dcp-t720dw, protocol: ipp, device: '{uri}'}}\n"
            "colas_ipp:\n"
            "  brother: {ipp_format: image/jpeg, espera_impresora_max_s: 10}\n")
        cmd = cmd_del_dockerfile()
        cmd[cmd.index("--timeout-graceful-shutdown") + 1] = str(gracia)
        cmd[cmd.index("--host") + 1] = "127.0.0.1"
        cmd[cmd.index("--port") + 1] = str(puerto)
        env = {**os.environ, "CONFIG_PATH": str(yml), "API_TOKEN": "", "APAGADO_MAX_S": str(apagado_s)}
        registro = tmp_path / f"uvicorn-{puerto}.log"
        salida = open(registro, "wb")
        p = subprocess.Popen([sys.executable, "-m", *cmd], cwd=API, env=env, stdout=salida, stderr=subprocess.STDOUT)
        procesos.append((p, salida))
        url = f"http://127.0.0.1:{puerto}"
        fin = time.monotonic() + 15
        while True:
            try:
                if httpx.get(f"{url}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert p.poll() is None and time.monotonic() < fin, registro.read_text(errors="replace")
            time.sleep(0.1)
        return p, url, registro

    yield arrancar
    for p, salida in procesos:
        if p.poll() is None:
            p.kill()
            p.wait()
        salida.close()


def _pedir_en_otro_hilo(url: str, pdf_url: str, usuario: str = "A") -> dict:
    caja: dict = {}

    def pedir():
        try:
            caja["r"] = httpx.post(f"{url}/document/brother", json={"pdf_url": pdf_url, "requesting_user_name": usuario},
                                   timeout=30)
        except httpx.HTTPError as e:
            caja["error"] = type(e).__name__

    hilo = threading.Thread(target=pedir, daemon=True)
    hilo.start()
    caja["hilo"] = hilo
    return caja


def _esperar(condicion, tope: float = 10.0) -> None:
    fin = time.monotonic() + tope
    while not condicion():
        assert time.monotonic() < fin
        time.sleep(0.02)


def _apagar(p) -> float:
    """SIGTERM, como docker stop, y cuánto tardó en salir."""
    t0 = time.monotonic()
    p.send_signal(signal.SIGTERM)
    p.wait(timeout=20)
    return time.monotonic() - t0


def test_al_apagar_el_documento_a_medias_termina_dentro_del_plazo(servicio):
    imp, pdfs = ImpresoraFalsa(segundos_por_hoja=0.5), ServidorPDF()
    try:
        pdfs.rutas["a"] = hacer_pdf(3, "A")  # con la consulta cada 1,5 s, unos 3 s después de la hoja 1
        p, url, registro = servicio(imp.uri, gracia=1, apagado_s=6)
        caja = _pedir_en_otro_hilo(url, pdfs.url("a"))
        _esperar(lambda: len(imp.aceptados) >= 1)
        segundos = _apagar(p)
        caja["hilo"].join(5)
        texto = registro.read_text(errors="replace")
        # uvicorn cortó la petición abierta al segundo (gracia) y la cola terminó el documento después
        assert "timeout graceful shutdown exceeded" in texto
        assert imp.orden() == [f"A:dashboard-brother-p{i}" for i in range(1, 4)]
        assert len(imp.pedidos) == 3
        assert "apagando: se espera" in texto and "quedaron documentos sin terminar" not in texto
        assert 1.0 <= segundos < 5.0, segundos
        assert "SECRETO123" not in texto
        # quien pidió recibe un corte o un 500 (para el dashboard, sin confirmar), nunca un 503 que diga que no salió
        assert "error" in caja or caja["r"].status_code == 500
    finally:
        imp.cerrar()
        pdfs.cerrar()


def test_al_apagar_lo_que_no_cabe_se_corta_a_los_segundos_desde_el_sigterm(servicio):
    """Sin el reloj desde el SIGTERM, la cola esperaba sus 90 s después de que uvicorn soltara las peticiones, y el SIGKILL de
    Docker la cortaba sin registro. Aquí, con 2 s de plazo total, sale a los 2 s aunque el documento necesite más. Lo que seguía
    en la cola responde servicio_detenido (1-dic-2026; antes impresora_no_responde, como si la Brother no contestara)."""
    imp, pdfs = ImpresoraFalsa(segundos_por_hoja=0.5), ServidorPDF()
    try:
        pdfs.rutas.update(a=hacer_pdf(10, "A"), b=hacer_pdf(1, "B"))
        p, url, registro = servicio(imp.uri, gracia=1, apagado_s=2)
        caja = _pedir_en_otro_hilo(url, pdfs.url("a"))
        _esperar(lambda: len(imp.aceptados) >= 1)
        caja_b = _pedir_en_otro_hilo(url, pdfs.url("b"), "B")
        _esperar(lambda: httpx.get(f"{url}/health", timeout=2).json()["colas"]["brother"]["esperando"] == 1)
        segundos = _apagar(p)
        caja["hilo"].join(5)
        caja_b["hilo"].join(5)
        texto = registro.read_text(errors="replace")
        assert 1.5 <= segundos < 3.0, segundos
        assert "quedaron documentos sin terminar" in texto
        assert "El servicio se detuvo con el documento en curso" in texto
        assert "doc 2: FALLA servicio_detenido" in texto and "impresora_no_responde" not in texto
        assert len(imp.aceptados) < 10
        assert all(x["usuario"] == "A" for x in imp.pedidos)  # de B no salió nada
        assert len({x["job_name"] for x in imp.aceptados}) == len(imp.aceptados)  # ninguna hoja repetida
    finally:
        imp.cerrar()
        pdfs.cerrar()
