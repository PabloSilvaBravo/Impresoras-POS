"""printers.yml de ida y vuelta (1-dic-2026): las opciones de la cola van en colas_ipp, una clave de nivel superior que el código que
corre hoy en la Pi (db39d6c) ignora. Ese código revienta con una clave que no conoce dentro de una impresora (TypeError en
PrinterConfig(**item)), así que se prueba con su config.py tal cual (tests/datos/config_db39d6c.py, igual a git show db39d6c)."""

from __future__ import annotations

import importlib.util
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import load_printers

DATOS = Path(__file__).parent / "datos"
PI = DATOS / "printers_pi_1dic2026.yml"   # el printers.yml de la Pi del 1-dic-2026 (con el sensor de la térmica) + colas_ipp


def config_viejo():
    spec = importlib.util.spec_from_file_location("config_db39d6c", DATOS / "config_db39d6c.py")
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def sin_colas_ipp(texto: str) -> str:
    return texto.split("\n# 1-dic-2026: opciones de la cola")[0] + "\n"


def test_la_copia_del_config_viejo_es_la_de_db39d6c():
    raiz = Path(__file__).resolve().parents[2]
    r = subprocess.run(["git", "-C", str(raiz), "show", "db39d6c:api/app/config.py"], capture_output=True)
    if r.returncode != 0:
        pytest.skip("sin git o sin el commit db39d6c en este clon")
    assert (DATOS / "config_db39d6c.py").read_bytes() == r.stdout


def test_db39d6c_arranca_con_el_printers_yml_que_trae_colas_ipp():
    viejo = config_viejo()
    printers = viejo.load_printers(str(PI))
    assert list(printers) == ["principal", "punto_de_venta", "etiquetas_100x150", "brother"]
    assert printers["etiquetas_100x150"].check_paper is True and printers["etiquetas_100x150"].default_gap_mm == 3
    assert printers["brother"].device == "ipp://192.168.1.42:631/ipp/print"


def test_db39d6c_entero_arranca_con_ese_printers_yml(tmp_path):
    """La app de db39d6c completa (git archive), importada como la importa uvicorn, con CONFIG_PATH al printers.yml con colas_ipp."""
    raiz = Path(__file__).resolve().parents[2]
    arch = subprocess.run(["git", "-C", str(raiz), "archive", "db39d6c", "api/app"], capture_output=True)
    if arch.returncode != 0:
        pytest.skip("sin git o sin el commit db39d6c en este clon")
    subprocess.run(["tar", "-x", "-C", str(tmp_path)], input=arch.stdout, check=True)
    r = subprocess.run([sys.executable, "-c", "import app.main as m; print(sorted(m._manager.printers))"],
                       cwd=tmp_path / "api", env={**os.environ, "CONFIG_PATH": str(PI), "API_TOKEN": ""},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    assert r.stdout.strip() == "['brother', 'etiquetas_100x150', 'principal', 'punto_de_venta']"


def test_db39d6c_revienta_con_las_opciones_dentro_de_la_impresora(tmp_path):
    """Por qué colas_ipp va afuera de la lista: así estaban en la ronda anterior, y el código viejo no arrancaba."""
    yml = tmp_path / "printers.yml"
    yml.write_text(sin_colas_ipp(PI.read_text()) + "    ipp_format: image/jpeg\n")
    with pytest.raises(TypeError):
        config_viejo().load_printers(str(yml))
    # el código nuevo no revienta: avisa y la ignora (va en colas_ipp)
    assert load_printers(str(yml))["brother"].ipp_format == "auto"


def test_el_codigo_nuevo_lee_colas_ipp_sin_tocar_lo_demas(caplog):
    caplog.set_level(logging.WARNING, logger="app.config")
    printers = load_printers(str(PI))
    b = printers["brother"]
    assert (b.ipp_format, b.ipp_pwg_type, b.ipp_busy_retry_s, b.ipp_timeout_s, b.espera_impresora_max_s) == \
        ("image/jpeg", "srgb_8", 45.0, 120.0, 60.0)
    viejo = config_viejo().load_printers(str(PI))
    for pid, cfg in viejo.items():  # todo lo que el código viejo lee, el nuevo lo lee igual
        nuevo = printers[pid]
        for campo, valor in vars(cfg).items():
            assert getattr(nuevo, campo) == valor, (pid, campo)
    assert caplog.records == []


def test_sin_colas_ipp_todo_como_antes(tmp_path):
    yml = tmp_path / "printers.yml"
    yml.write_text(sin_colas_ipp(PI.read_text()))
    b = load_printers(str(yml))["brother"]
    assert (b.ipp_format, b.ipp_pwg_type, b.ipp_busy_retry_s, b.ipp_timeout_s, b.espera_impresora_max_s) == \
        ("auto", "srgb_8", 45.0, 120.0, 60.0)


def test_lo_que_no_calza_se_avisa_y_no_bota_el_servicio(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="app.config")
    yml = tmp_path / "printers.yml"
    yml.write_text(sin_colas_ipp(PI.read_text()).replace("    check_paper: true", "    check_paper: true\n    sensor_raro: 3")
                   + "colas_ipp:\n"
                   + "  brother: {ipp_formatt: image/jpeg, espera_impresora_max_s: 30}\n"
                   + "  principal: {ipp_format: image/jpeg}\n"
                   + "  no_existe: {ipp_format: image/jpeg}\n")
    printers = load_printers(str(yml))
    assert len(printers) == 4
    assert printers["brother"].ipp_format == "auto" and printers["brother"].espera_impresora_max_s == 30
    assert printers["principal"].ipp_format == "auto"
    avisos = "\n".join(r.getMessage() for r in caplog.records)
    for texto in ("sensor_raro", "ipp_formatt", "colas_ipp.principal", "colas_ipp.no_existe"):
        assert texto in avisos, texto
    # y el código viejo también arranca con este archivo salvo por la clave desconocida dentro de la impresora (lo de siempre)
    with pytest.raises(TypeError):
        config_viejo().load_printers(str(yml))


@pytest.mark.parametrize("colas", ["colas_ipp: 3\n", "colas_ipp:\n  brother: image/jpeg\n", "colas_ipp:\n"])
def test_colas_ipp_mal_armado_se_ignora(tmp_path, colas):
    yml = tmp_path / "printers.yml"
    yml.write_text(sin_colas_ipp(PI.read_text()) + colas)
    assert load_printers(str(yml))["brother"].ipp_format == "auto"
    assert len(config_viejo().load_printers(str(yml))) == 4


def test_el_ejemplo_del_repo_arranca_con_los_dos_codigos(tmp_path):
    ejemplo = Path(__file__).resolve().parents[1] / "config" / "printers.example.yml"
    assert len(config_viejo().load_printers(str(ejemplo))) == len(load_printers(str(ejemplo))) >= 1
    # con la Brother y su colas_ipp descomentados, como dice el ejemplo
    lineas = ejemplo.read_text().splitlines()
    activo = []
    dentro = False
    for linea in lineas:
        if linea.strip().startswith("# >>>"):
            dentro = True
            continue
        if linea.strip().startswith("# <<<"):
            dentro = False
            continue
        activo.append(linea.replace("# ", "", 1) if dentro and linea.lstrip().startswith("# ") else linea)
    yml = tmp_path / "printers.yml"
    yml.write_text("\n".join(activo) + "\n")
    viejo, nuevo = config_viejo().load_printers(str(yml)), load_printers(str(yml))
    assert "brother" in viejo and nuevo["brother"].ipp_format == "image/jpeg"
