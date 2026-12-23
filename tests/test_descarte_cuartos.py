"""Marca "va para descarte" y cuartos de la ubre que funcionan (Jaime, 2026-12-23).

El animal marcado sigue ACTIVO (cuenta en el inventario); solo aparece en la
lista de trabajo Descarte y con un aviso en la ficha y en el resumen del arete.
"""
import sqlite3
from datetime import date, timedelta

import pytest

from src.db.database import Database
from src.engine.dashboard_data import datos_ficha_animal
from src.engine.resumen_animal import resumen_animal
from src.engine.tareas import datos_tareas, invalidar_cache

HOY = date.today()


def _d(dias: int) -> str:
    return (HOY + timedelta(days=dias)).isoformat()


@pytest.fixture
def db(tmp_path):
    invalidar_cache()
    d = Database(str(tmp_path / "t.db")).create_tables()
    d.registrar_animal("V1", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-1500))
    d.registrar_animal("T9", sexo="Macho", estado="ACTIVO", fecha_nacimiento=_d(-900))
    yield d
    d.close()


def test_marcar_y_quitar_descarte(db):
    db.marcar_descarte("V1", True, motivo="Mastitis repetida")
    f = datos_ficha_animal(db, "V1")
    assert f["para_descarte"] is True
    assert f["descarte_motivo"] == "Mastitis repetida"
    assert f["descarte_fecha"] == HOY.isoformat()
    assert f["estado"] == "ACTIVO"  # sigue en el hato

    db.marcar_descarte("V1", False)
    f = datos_ficha_animal(db, "V1")
    assert f["para_descarte"] is False
    assert f["descarte_motivo"] is None and f["descarte_fecha"] is None


def test_remarcar_conserva_fecha_original(db):
    db.marcar_descarte("V1", True, fecha="2026-01-05")
    db.marcar_descarte("V1", True, motivo="Vieja")
    f = datos_ficha_animal(db, "V1")
    assert f["descarte_fecha"] == "2026-01-05"
    assert f["descarte_motivo"] == "Vieja"


def test_cuartos_validos_e_invalidos(db):
    db.fijar_cuartos("V1", 3)
    assert datos_ficha_animal(db, "V1")["cuartos_funcionales"] == 3
    db.fijar_cuartos("V1", "")
    assert datos_ficha_animal(db, "V1")["cuartos_funcionales"] is None
    with pytest.raises(ValueError):
        db.fijar_cuartos("V1", 5)
    with pytest.raises(ValueError):
        db.fijar_cuartos("V1", 0)


def test_lista_descarte_incluye_marcados_primero(db):
    db.marcar_descarte("T9", True, motivo="Mal temperamento")
    db.registrar_animal("V2", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-4000))  # vieja: candidata
    invalidar_cache()
    lista = datos_tareas(db, HOY)["descarte"]
    tags = [x["tag"] for x in lista]
    assert tags[0] == "T9"  # macho marcado a mano, primero
    assert "V2" in tags
    assert "Marcado para descarte: Mal temperamento" in lista[0]["motivo"]
    assert "V1" not in tags


def test_vaca_con_dos_cuartos_es_candidata(db):
    db.fijar_cuartos("V1", 2)
    invalidar_cache()
    lista = datos_tareas(db, HOY)["descarte"]
    fila = next(x for x in lista if x["tag"] == "V1")
    assert "2 cuartos de ubre" in fila["motivo"]
    assert fila["marcado"] is False


def test_resumen_arete_trae_descarte_y_cuartos(db):
    db.marcar_descarte("V1", True)
    db.fijar_cuartos("V1", 3)
    r = resumen_animal(db, "V1")
    assert r["para_descarte"] is True
    assert r["cuartos"] == 3


def test_vendido_no_muestra_para_descarte_en_resumen(db):
    db.marcar_descarte("V1", True)
    db.execute("UPDATE animales SET estado = 'VENDIDO' WHERE tag = 'V1'")
    assert resumen_animal(db, "V1")["para_descarte"] is False
    invalidar_cache()
    assert all(x["tag"] != "V1" for x in datos_tareas(db, HOY)["descarte"])


def test_migracion_agrega_columnas_a_base_vieja(tmp_path):
    ruta = str(tmp_path / "vieja.db")
    con = sqlite3.connect(ruta)
    con.execute("CREATE TABLE animales (id_animal INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT UNIQUE NOT NULL, "
                "nombre TEXT, sexo TEXT, raza TEXT, fecha_nacimiento TEXT, madre_id INTEGER, padre_id INTEGER, "
                "potrero_id INTEGER, estado TEXT, notas TEXT)")
    con.execute("INSERT INTO animales (tag, sexo, estado) VALUES ('A1', 'Hembra', 'ACTIVO')")
    con.commit()
    con.close()
    d = Database(ruta).create_tables()
    cols = {r[1] for r in d.conn.execute("PRAGMA table_info(animales)").fetchall()}
    assert {"para_descarte", "descarte_motivo", "descarte_fecha", "cuartos_funcionales"} <= cols
    d.fijar_cuartos("A1", 4)
    d.close()


def test_endpoint_editar_descarte_y_cuartos(tmp_path):
    flask = pytest.importorskip("flask")  # noqa: F841
    from src.pwa.app import crear_app
    ruta = str(tmp_path / "api.db")
    d = Database(ruta).create_tables()
    d.registrar_animal("47", sexo="Hembra", estado="ACTIVO", nombre="Pinta")
    d.close()
    app = crear_app(ruta, password="clave")
    app.config.update({"TESTING": True})
    c = app.test_client()
    c.post("/login", data={"password": "clave"})

    r = c.put("/api/animal/47", json={"para_descarte": True, "descarte_motivo": "Poca leche",
                                      "cuartos_funcionales": "2"})
    assert r.status_code == 200, r.get_json()
    f = c.get("/api/ficha/47").get_json()
    assert f["para_descarte"] is True and f["descarte_motivo"] == "Poca leche"
    assert f["cuartos_funcionales"] == 2

    # Un cliente viejo que no manda los campos no los borra.
    c.put("/api/animal/47", json={"nombre": "Pinta 2"})
    f = c.get("/api/ficha/47").get_json()
    assert f["para_descarte"] is True and f["cuartos_funcionales"] == 2

    c.put("/api/animal/47", json={"para_descarte": False, "cuartos_funcionales": ""})
    f = c.get("/api/ficha/47").get_json()
    assert f["para_descarte"] is False and f["cuartos_funcionales"] is None

    r = c.put("/api/animal/47", json={"cuartos_funcionales": 7})
    assert r.status_code == 400
