# -*- coding: utf-8 -*-
"""Traslado de un lote entero en Últimos eventos: un renglón por lote (no
uno por animal), buscable por arete y que se deshace completo."""
import os
import tempfile

import pytest

from src.db.database import Database
from src.engine.dashboard_data import conteos_tablero, eventos_finca


@pytest.fixture
def db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    d = Database(path)
    d.create_tables()
    a = d.execute("INSERT INTO potreros (nombre) VALUES ('CASA ABAJO')").lastrowid
    d.execute("INSERT INTO potreros (nombre) VALUES ('LAGUNA')")
    d.resolve_animal("V100", crear=True, sexo="Hembra")
    d.registrar_parto(vaca_tag="V100", fecha="2026-12-20", id_cria_tag="C200",
                      sexo_cria="Hembra", estado_cria="VIVO")
    for i in range(92):
        aid = d.resolve_animal("A%03d" % i, crear=True, sexo="Hembra")
        d.execute("UPDATE animales SET potrero_id = ? WHERE id_animal = ?", (a, aid))
        d.registrar_traslado(animal_tag="A%03d" % i, fecha="2026-12-28", potrero_origen="CASA ABAJO",
                             potrero_destino="LAGUNA", registrado_por=7)
    # Un traslado suelto de otro día queda como renglón propio.
    d.registrar_traslado(animal_tag="V100", fecha="2026-12-27", potrero_origen="CASA ABAJO",
                         potrero_destino="LAGUNA", registrado_por=7)
    yield d
    d.close()
    try:
        os.remove(path)
    except Exception:
        pass


def test_lote_sale_en_un_renglon_y_no_tapa_los_demas(db):
    eventos = conteos_tablero(db)["eventos_recientes"]
    traslados = [e for e in eventos if e["tipo"] == "TRASLADO"]
    assert len(traslados) == 2
    lote = traslados[0]
    assert lote["detalle_label"] == "LOTE:92"
    assert lote["tag"] == ""
    assert len(lote["detalle_tag"].split()) == 92
    assert lote["descripcion"] == "CASA ABAJO ➔ LAGUNA"
    assert traslados[1]["tag"] == "V100" and traslados[1]["detalle_label"] == ""
    # El parto sigue a la vista.
    assert any(e["tipo"] == "PARTO" for e in eventos)


def test_buscar_por_arete_encuentra_el_lote(db):
    filas = eventos_finca(db, q="A050", agrupar_lotes=True)
    assert len(filas) == 1 and filas[0]["detalle_label"] == "LOTE:92"


def test_asistente_sigue_contando_por_animal(db):
    filas = eventos_finca(db, tipo="TRASLADO", limite=500)
    assert len(filas) == 93


def test_deshacer_lote_completo(db):
    lote = eventos_finca(db, tipo="TRASLADO", agrupar_lotes=True)[0]
    res = db.eliminar_evento("traslado_lote", lote["id"])
    assert res["ok"] and res["borrados"] == 92
    casa = db.query_one("SELECT id FROM potreros WHERE nombre = 'CASA ABAJO'")["id"]
    assert db.get_animal("A010")["potrero_id"] == casa
    restantes = eventos_finca(db, tipo="TRASLADO", limite=500)
    assert [e["tag"] for e in restantes] == ["V100"]
