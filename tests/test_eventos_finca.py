# -*- coding: utf-8 -*-
"""Últimos eventos de la finca (Tablero): 50 por defecto y buscador por tipo,
texto y paginación (/api/eventos/finca)."""
import json
import os
import tempfile

import pytest

from src.db.database import Database
from src.engine.dashboard_data import LIMITE_EVENTOS_TABLERO, conteos_tablero, eventos_finca
from src.pwa.app import crear_app


@pytest.fixture
def ruta_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    d = Database(path)
    d.create_tables()
    d.resolve_animal("V100", crear=True, sexo="Hembra")
    d.registrar_parto(vaca_tag="V100", fecha="2026-10-01", id_cria_tag="C200",
                      sexo_cria="Hembra", estado_cria="VIVO")
    d.resolve_animal("V101", crear=True, sexo="Hembra")
    d.registrar_muerte("V101", fecha="2026-10-05", causa_presunta="Rayo")
    d.resolve_animal("N300", crear=True, sexo="Macho")
    d.registrar_venta("N300", fecha="2026-10-07", comprador="Don Luis", precio=2500000)
    for i in range(60):
        dia = 1 + (i % 28)
        d.registrar_pesaje(animal_tag="P%03d" % i, fecha="2026-09-%02d" % dia, peso_kg=200 + i)
    d.close()
    yield path
    try:
        os.remove(path)
    except Exception:
        pass


def test_tablero_trae_50_eventos(ruta_db):
    assert LIMITE_EVENTOS_TABLERO >= 50
    d = Database(ruta_db)
    try:
        out = conteos_tablero(d)
    finally:
        d.close()
    assert len(out["eventos_recientes"]) == 50
    # Del más reciente al más viejo.
    assert out["eventos_recientes"][0]["tipo"] == "VENTA"


def test_filtrar_por_tipo_y_texto(ruta_db):
    d = Database(ruta_db)
    try:
        partos = eventos_finca(d, tipo="PARTO")
        assert [e["tag"] for e in partos] == ["V100"]
        assert partos[0]["detalle_tag"] == "C200"
        muertes = eventos_finca(d, tipo="muerte")
        assert [e["tag"] for e in muertes] == ["V101"]
        ventas = eventos_finca(d, tipo="VENTA")
        assert [e["tag"] for e in ventas] == ["N300"]
        # Texto: arete de la cría, comprador en el detalle.
        assert [e["tag"] for e in eventos_finca(d, q="C200")] == ["V100"]
        assert [e["tag"] for e in eventos_finca(d, q="luis")] == ["N300"]
        assert eventos_finca(d, tipo="PARTO", q="N300") == []
        # Fechas
        assert all(e["fecha"] >= "2026-10-01" for e in eventos_finca(d, desde="2026-10-01"))
        # Paginación
        pag1 = eventos_finca(d, tipo="PESAJE", limite=50)
        pag2 = eventos_finca(d, tipo="PESAJE", limite=50, offset=50)
        assert len(pag1) == 50 and len(pag2) == 10
        assert not {e["id"] for e in pag1} & {e["id"] for e in pag2}
    finally:
        d.close()


def test_api_eventos_finca(ruta_db):
    fd_u, users_path = tempfile.mkstemp(suffix=".json")
    os.close(fd_u)
    with open(users_path, "w", encoding="utf-8") as f:
        json.dump([{"user_id": 1, "username": "owner", "rol": "OWNER"}], f)
    app = crear_app(db_path=ruta_db, users_file=users_path)
    client = app.test_client()
    assert client.get("/api/eventos/finca?tipo=VENTA").status_code == 401
    with client.session_transaction() as sess:
        sess["autenticado"] = True
        sess["user_id"] = 1
        sess["username"] = "owner"
        sess["rol"] = "OWNER"
    r = client.get("/api/eventos/finca?tipo=VENTA")
    assert r.status_code == 200
    d = r.get_json()
    assert d["ok"] and [e["tag"] for e in d["eventos"]] == ["N300"] and d["hay_mas"] is False
    r = client.get("/api/eventos/finca?tipo=PESAJE&limite=50")
    d = r.get_json()
    assert len(d["eventos"]) == 50 and d["hay_mas"] is True
    r = client.get("/api/eventos/finca?tipo=PESAJE&limite=50&offset=50")
    d = r.get_json()
    assert len(d["eventos"]) == 10 and d["hay_mas"] is False
    os.remove(users_path)


def test_palpaciones_y_celos_salen_en_eventos(ruta_db):
    """Jaime buscaba la A066 y no veía su palpación: los diagnósticos de
    gestación y los celos no estaban en el listado de eventos."""
    d = Database(ruta_db)
    try:
        d.registrar_diagnostico("V100", fecha="2026-12-21", resultado="VACIA",
                                metodo="TACTO", responsable="Pedro")
        d.registrar_diagnostico("V101", fecha="2026-12-22", resultado="PREÑADA",
                                dias_gestacion=60, metodo="ECOGRAFIA")
        d.registrar_celo("V100", fecha="2026-12-23", am_pm="AM")
        palp = eventos_finca(d, tipo="PALPACION")
        assert [e["tag"] for e in palp] == ["V101", "V100"]
        assert palp[0]["tipo"] == "DIAGNOSTICO"
        assert palp[0]["descripcion"] == "Preñada · 60 días · Ecografía"
        assert palp[1]["descripcion"] == "Vacía · Tacto"
        assert palp[1]["notas"] == "Palpó: Pedro"
        # Todos los eventos + arete: aparece la palpación (y el celo).
        tipos_v100 = [e["tipo"] for e in eventos_finca(d, q="V100")]
        assert "DIAGNOSTICO" in tipos_v100 and "CELO" in tipos_v100
        celos = eventos_finca(d, tipo="CELO")
        assert [e["descripcion"] for e in celos] == ["Celo AM"]
        # El botón borrar del listado manda tipo "diagnostico" y "celo".
        assert d.eliminar_evento("diagnostico", palp[1]["id"])["ok"]
        assert d.eliminar_evento("celo", celos[0]["id"])["ok"]
    finally:
        d.close()
