# -*- coding: utf-8 -*-
"""Una monta natural (o una IA sobre celo visto) cuenta como celo de la vaca
ese día en "Celos recientes" y en el KPI "Celos (7 días)". La IATF no, y un
celo anotado el mismo día de la monta no se cuenta doble."""
import os
import tempfile
from datetime import date, timedelta

import pytest

from src.db.database import Database
from src.engine.dashboard_data import conteos_tablero, datos_reproduccion


def _hace(n):
    return (date.today() - timedelta(days=n)).isoformat()


@pytest.fixture
def db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    d = Database(path)
    d.create_tables()
    ids = {t: d.resolve_animal(t, crear=True, sexo="Hembra") for t in ("V1", "V2", "V3", "V4", "V5")}
    ex = d.conn.execute
    # V1: solo monta natural con T01 (el caso de JA224).
    ex("INSERT INTO servicios (vaca_id, fecha, tipo_servicio, toro_pajilla) VALUES (?,?,?,?)",
       (ids["V1"], _hace(2), "MONTA", "T01"))
    # V2: celo anotado + IA el mismo día -> una sola fila (Celo).
    ex("INSERT INTO celos (vaca_id, fecha, am_pm) VALUES (?,?,?)", (ids["V2"], _hace(3), "AM"))
    ex("INSERT INTO servicios (vaca_id, fecha, tipo_servicio, toro_pajilla) VALUES (?,?,?,?)",
       (ids["V2"], _hace(3), "IA", "PAJ9"))
    # V3: IATF -> no es celo visto.
    ex("INSERT INTO servicios (vaca_id, fecha, tipo_servicio) VALUES (?,?,?)", (ids["V3"], _hace(1), "IATF"))
    # V4: monta vieja, fuera de la ventana.
    ex("INSERT INTO servicios (vaca_id, fecha, tipo_servicio) VALUES (?,?,?)", (ids["V4"], _hace(400), "MONTA"))
    # V5: dos montas el mismo día -> una sola fila.
    for _ in range(2):
        ex("INSERT INTO servicios (vaca_id, fecha, tipo_servicio, toro_pajilla) VALUES (?,?,?,?)",
           (ids["V5"], _hace(20), "MN", "T02"))
    d.conn.commit()
    yield d
    d.close()
    os.remove(path)


def test_celos_recientes_incluye_montas(db):
    filas = datos_reproduccion(db)["celos_recientes"]
    por_tag = {}
    for f in filas:
        por_tag.setdefault(f["tag"], []).append(f)
    assert por_tag["V1"][0]["origen"] == "MONTA" and por_tag["V1"][0]["toro"] == "T01"
    assert len(por_tag["V2"]) == 1 and por_tag["V2"][0]["origen"] == "CELO"
    assert "V3" not in por_tag
    assert "V4" not in por_tag
    assert len(por_tag["V5"]) == 1
    assert [f["fecha"] for f in filas] == sorted((f["fecha"] for f in filas), reverse=True)


def test_kpi_celos_7_dias_cuenta_montas(db):
    # V1 (monta) + V2 (celo/IA mismo día); no V3 (IATF), V5 fuera de 7 días.
    assert conteos_tablero(db)["celos_7d"] == 2
