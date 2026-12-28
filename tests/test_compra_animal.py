"""Registrar > Compra Animal.

Crea el animal nuevo ACTIVO y guarda el movimiento COMPRA con su precio en un
solo paso (sale en Finanzas como egreso de compra de animales y en el costo
del animal). El arete tiene que ser nuevo. Deshacer la compra borra el animal
si no tiene nada más registrado.
"""
import json
from datetime import date, timedelta

import pytest

flask = pytest.importorskip("flask", reason="Flask no instalado")

from src.db.database import Database
from src.engine.calidad_datos import avisos_al_guardar
from src.engine.costeo_real import gastos_del_animal
from src.pwa.app import crear_app

HOY = date.today().isoformat()


@pytest.fixture
def db_file(tmp_path):
    ruta = str(tmp_path / "bitacora_compra.db")
    d = Database(ruta)
    d.create_tables()
    d.resolve_potrero("GUAYABAL", crear=True)
    d.registrar_animal("V10", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2019-01-01")
    d.registrar_animal("V11", sexo="Hembra", estado="VENDIDO", fecha_nacimiento="2018-01-01")
    d.close()
    return ruta


@pytest.fixture
def client(db_file):
    app = crear_app(db_file, password="clave-de-prueba")
    app.config.update({"TESTING": True})
    c = app.test_client()
    c.post("/login", data={"password": "clave-de-prueba"})
    return c


def _sync(client, payload, id_local="c1", fecha=HOY):
    r = client.post("/api/sync", json={"eventos": [
        {"tipo": "compra", "id_local": id_local, "fecha": fecha, "payload": payload}]})
    assert r.status_code == 200
    return r.get_json()


def _payload(**extra):
    p = {"animal_tag": "N500", "sexo": "Hembra", "precio": 2800000, "vendedor": "Finca La Esperanza",
         "peso_kg": 380, "potrero": "GUAYABAL", "fecha_nacimiento": "2025-06-01", "raza": "Gyr",
         "color": "Mosca", "notas": "Guía ICA 1234"}
    p.update(extra)
    return p


def test_compra_crea_animal_activo_con_precio_y_pesaje(client, db_file):
    res = _sync(client, _payload())
    assert res["errores"] == [] and res["procesados"] == 1
    d = Database(db_file)
    try:
        a = d.get_animal("N500")
        assert a["estado"] == "ACTIVO"
        assert a["sexo"] == "Hembra" and a["raza"] == "Gyr" and a["color"] == "Mosca"
        assert str(a["fecha_nacimiento"])[:10] == "2025-06-01"
        assert a["potrero_id"] == d.potrero_id("GUAYABAL")
        assert "Finca La Esperanza" in a["notas"]
        mov = d.query("SELECT * FROM movimientos WHERE animal_id = ?", (a["id_animal"],))
        assert len(mov) == 1
        assert mov[0]["tipo_movimiento"] == "COMPRA"
        assert mov[0]["precio"] == 2800000
        assert mov[0]["procedencia_destino"] == "Finca La Esperanza"
        pes = d.query("SELECT peso_kg, evento FROM pesajes WHERE animal_id = ?", (a["id_animal"],))
        assert [(p["peso_kg"], p["evento"]) for p in pes] == [(380, "PESAJE_COMPRA")]
        # Finanzas: egreso por compra de animales, sin duplicar en la tabla finanzas.
        cats = d.resumen_finanzas(HOY, HOY)["categorias"]
        assert any(c["categoria"] == "COMPRA_ANIMAL" and c["total"] == 2800000 for c in cats)
        assert d.query_one("SELECT COUNT(*) n FROM finanzas")["n"] == 0
        # Costo del animal: su precio de compra.
        assert gastos_del_animal(d, a["id_animal"])["compra"] == 2800000
    finally:
        d.close()


def test_compra_reenviada_no_duplica(client, db_file):
    _sync(client, _payload(), id_local="a")
    res = _sync(client, _payload(), id_local="b")
    assert res["errores"] == []
    d = Database(db_file)
    try:
        aid = d.animal_id("N500")
        assert d.query_one("SELECT COUNT(*) n FROM movimientos WHERE animal_id = ?", (aid,))["n"] == 1
        assert d.query_one("SELECT COUNT(*) n FROM pesajes WHERE animal_id = ?", (aid,))["n"] == 1
    finally:
        d.close()


@pytest.mark.parametrize("tag", ["V10", "v10", "V11"])
def test_arete_existente_no_se_pisa(client, db_file, tag):
    res = _sync(client, _payload(animal_tag=tag))
    assert res["errores"] and "Ya hay un animal" in res["errores"][0]
    d = Database(db_file)
    try:
        aid = d.animal_id(tag)
        assert d.query_one("SELECT COUNT(*) n FROM movimientos WHERE animal_id = ?", (aid,))["n"] == 0
        assert d.get_animal(tag)["raza"] is None
    finally:
        d.close()


def test_compra_sin_datos_opcionales(client, db_file):
    res = _sync(client, {"animal_tag": "M7", "sexo": "Macho", "precio": 1500000})
    assert res["errores"] == []
    d = Database(db_file)
    try:
        a = d.get_animal("M7")
        assert a["estado"] == "ACTIVO" and a["sexo"] == "Macho"
        assert d.query_one("SELECT COUNT(*) n FROM pesajes WHERE animal_id = ?", (a["id_animal"],))["n"] == 0
    finally:
        d.close()


def test_operario_no_registra_compras(db_file, tmp_path):
    u_path = str(tmp_path / "users.json")
    with open(u_path, "w", encoding="utf-8") as f:
        json.dump([{"user_id": 4, "nombre": "Pedro", "rol": "TRABAJADOR", "pin": "3333"}], f)
    app = crear_app(db_file, users_file=u_path, password="clave-de-prueba")
    app.config.update({"TESTING": True})
    c = app.test_client()
    c.post("/login", data={"pin": "3333"})
    res = _sync(c, _payload())
    assert res["errores"] and "operario" in res["errores"][0]
    assert "c1" in res["ids_ok"]
    d = Database(db_file)
    try:
        assert d.animal_id("N500") is None
    finally:
        d.close()


def test_avisos_al_guardar_compra(db_file):
    d = Database(db_file)
    try:
        assert avisos_al_guardar(d, "compra", "N900", HOY, {}) == []
        av = avisos_al_guardar(d, "compra", "V10", HOY, {})
        assert len(av) == 1 and "Ya hay un animal con el arete V10" in av[0]
        futuro = (date.today() + timedelta(days=10)).isoformat()
        av2 = avisos_al_guardar(d, "compra", "N900", HOY, {"fecha_nacimiento": futuro})
        assert any("nacimiento" in a for a in av2)
        d.registrar_compra("N901", fecha=HOY, precio=1000000, sexo="Hembra")
        av3 = avisos_al_guardar(d, "compra", "N901", HOY, {})
        assert av3 and "ya está registrada" in av3[0]
    finally:
        d.close()


def test_deshacer_compra_borra_animal_sin_historia(db_file):
    d = Database(db_file)
    try:
        mid = d.registrar_compra("N600", fecha=HOY, precio=2000000, sexo="Hembra", peso_kg=300)
        assert d.eliminar_registro("movimientos", mid)
        assert d.animal_id("N600") is None
        assert d.query_one("SELECT COUNT(*) n FROM pesajes")["n"] == 0
    finally:
        d.close()


def test_deshacer_compra_conserva_animal_con_historia(db_file):
    d = Database(db_file)
    try:
        mid = d.registrar_compra("N601", fecha=HOY, precio=2000000, sexo="Hembra")
        d.registrar_pesaje("N601", fecha=HOY, peso_kg=320)
        assert d.eliminar_registro("movimientos", mid)
        a = d.get_animal("N601")
        assert a is not None and a["estado"] == "ACTIVO"
        assert d.query_one("SELECT COUNT(*) n FROM movimientos WHERE animal_id = ?", (a["id_animal"],))["n"] == 0
    finally:
        d.close()
