"""Resumen corto del animal al escribir el arete en Registrar."""
from datetime import date, timedelta

import pytest

from src.db.database import Database
from src.engine.dashboard_data import datos_buscar
from src.engine.resumen_animal import resumen_animal
from src.engine.tareas import invalidar_cache

HOY = date.today()


def _d(dias: int) -> str:
    return (HOY + timedelta(days=dias)).isoformat()


@pytest.fixture
def db(tmp_path):
    invalidar_cache()
    d = Database(str(tmp_path / "t.db")).create_tables()
    d.registrar_animal("V10", nombre="LUNA", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-2000))
    d.registrar_animal("V10-3", sexo="Macho", estado="ACTIVO", fecha_nacimiento=_d(-40), madre_tag="V10")
    d.registrar_parto("V10", fecha=_d(-40), id_cria_tag="V10-3", sexo_cria="MACHO")
    d.registrar_pesaje("V10", fecha=_d(-5), peso_kg=480)
    d.registrar_animal("N5", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-500))
    yield d
    d.close()


def test_vaca_con_cria_y_peso(db):
    r = resumen_animal(db, "V10")
    assert r["existe"] is True
    assert r["tag"] == "V10" and r["nombre"] == "LUNA"
    assert r["estado"] == "ACTIVO"
    assert r["cria_al_pie"] == "V10-3"
    assert r["ultimo_peso"] == {"kg": 480, "fecha": _d(-5)}
    assert r["ultimo_parto"] == _d(-40)
    assert r["edad"] and "(" in r["edad"]
    assert r["fisio"] and r["fisio"]["texto"]
    assert r["baja"] is None


def test_vaca_prenada_muestra_prenez(db):
    db.registrar_servicio("N5", fecha=_d(-100), tipo_servicio="IA")
    db.registrar_diagnostico("N5", fecha=_d(-40), resultado="PREÑADA")
    r = resumen_animal(db, "N5")
    assert r["repro"] and "Preñada" in r["repro"]["texto"]


def test_cria_no_muestra_estado_reproductivo(db):
    r = resumen_animal(db, "V10-3")
    assert r["madre"] == "V10"
    assert r["repro"] is None
    assert r["cria_al_pie"] is None


def test_arete_inexistente(db):
    assert resumen_animal(db, "NO-EXISTE") == {"existe": False, "tag": "NO-EXISTE"}
    assert resumen_animal(db, "  ")["existe"] is False


def test_vendido_avisa_baja_sin_cria(db):
    db.registrar_venta("V10", fecha=_d(-3), comprador="X", precio=100)
    r = resumen_animal(db, "V10")
    assert r["existe"] is True
    assert r["estado"] == "VENDIDO"
    assert r["baja"] == {"estado": "VENDIDO", "fecha": _d(-3)}
    assert r["cria_al_pie"] is None


def test_lista_completa_trae_nacimiento_y_solo_activos(db):
    db.registrar_venta("N5", fecha=_d(-1), comprador="X", precio=1)
    animales = {a["tag"]: a for a in datos_buscar(db, "")["animales"]}
    assert "N5" not in animales
    assert animales["V10"]["fecha_nacimiento"] == _d(-2000)
    assert "potrero" in animales["V10"]


def test_endpoint_resumen(tmp_path):
    from src.pwa.app import crear_app

    ruta = str(tmp_path / "e.db")
    d = Database(ruta).create_tables()
    d.registrar_animal("47", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-1500))
    d.close()
    app = crear_app(ruta, password="clave-de-prueba")
    if app is None:
        pytest.skip("Flask no instalado")
    c = app.test_client()
    c.post("/login", data={"password": "clave-de-prueba"})
    r = c.get("/api/animal/47/resumen")
    assert r.status_code == 200
    assert r.get_json()["existe"] is True
    r2 = c.get("/api/animal/9999/resumen")
    assert r2.get_json() == {"existe": False, "tag": "9999"}


def test_endpoint_resumenes_sin_senal_solo_activos(tmp_path):
    """Todos los resúmenes de una vez para guardarlos en el celular: solo el
    hato activo (los vendidos/muertos no son inventario presente)."""
    from src.pwa.app import crear_app

    ruta = str(tmp_path / "s.db")
    d = Database(ruta).create_tables()
    d.registrar_animal("A1", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-1500))
    d.registrar_animal("A2", sexo="Macho", estado="ACTIVO", fecha_nacimiento=_d(-200))
    d.registrar_animal("V9", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-1500))
    d.registrar_venta("V9", fecha=_d(-2), comprador="X", precio=1)
    d.registrar_animal("N0", sexo="Hembra", fecha_nacimiento=_d(-900))
    d.execute("UPDATE animales SET estado = NULL WHERE tag = 'N0'")
    d.close()
    app = crear_app(ruta, password="clave-de-prueba")
    if app is None:
        pytest.skip("Flask no instalado")
    c = app.test_client()
    assert c.get("/api/sin-senal/resumenes").status_code in (302, 401)
    c.post("/login", data={"password": "clave-de-prueba"})
    r = c.get("/api/sin-senal/resumenes")
    assert r.status_code == 200
    datos = r.get_json()
    assert datos["ok"] is True
    tags = sorted(a["tag"] for a in datos["animales"])
    assert tags == ["A1", "A2"]
    assert all(a["existe"] and a["estado"] == "ACTIVO" for a in datos["animales"])
