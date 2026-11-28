"""Casilla "Vender también la cría (al pie)" de Registrar > Venta.

Con payload.vender_cria, además de la vaca se vende su cría activa sin
destetar: cada una queda como su propia venta y las dos pasan a VENDIDO.
El precio es el total; si se indica precio_cria se reparte entre las dos.
"""
from datetime import date, timedelta

import pytest

flask = pytest.importorskip("flask", reason="Flask no instalado")

from src.db.database import Database
from src.engine.calidad_datos import avisos_al_guardar
from src.pwa.app import crear_app


def _hace(dias):
    return (date.today() - timedelta(days=dias)).isoformat()


@pytest.fixture
def db_file(tmp_path):
    ruta = str(tmp_path / "bitacora_venta_cria.db")
    d = Database(ruta)
    d.create_tables()
    d.registrar_animal("V70", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2020-01-01")
    d.registrar_parto(vaca_tag="V70", fecha=_hace(90), sexo_cria="HEMBRA", id_cria_tag="V70H")
    d.registrar_animal("V80", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2020-01-01")
    d.close()
    return ruta


@pytest.fixture
def client(db_file):
    app = crear_app(db_file, password="clave-de-prueba")
    app.config.update({"TESTING": True})
    c = app.test_client()
    c.post("/login", data={"password": "clave-de-prueba"})
    return c


def _sync(client, payload, id_local, fecha=None):
    fecha = fecha or date.today().isoformat()
    r = client.post("/api/sync", json={"eventos": [
        {"tipo": "venta", "id_local": id_local, "fecha": fecha, "payload": payload}]})
    assert r.status_code == 200
    assert r.get_json()["errores"] == []


def _venta(db_file, tag):
    d = Database(db_file)
    try:
        aid = d.resolve_animal(tag)
        est = d.get_animal(aid)["estado"]
        mov = d.query_one("SELECT precio, notas FROM movimientos WHERE animal_id = ? "
                          "AND tipo_movimiento = 'VENTA'", (aid,))
        n = d.query_one("SELECT COUNT(*) n FROM movimientos WHERE animal_id = ? "
                        "AND tipo_movimiento = 'VENTA'", (aid,))["n"]
        return est, (dict(mov) if mov else None), n
    finally:
        d.close()


def test_venta_con_cria_vende_las_dos_precio_total_en_vaca(client, db_file):
    _sync(client, {"animal_tag": "V70", "comprador": "Finca X", "precio": 7500000,
                   "motivo": "Vaca en producción", "vender_cria": True}, "v1")
    est_v, mov_v, _ = _venta(db_file, "V70")
    est_c, mov_c, _ = _venta(db_file, "V70H")
    assert est_v == "VENDIDO" and est_c == "VENDIDO"
    assert mov_v["precio"] == 7500000
    assert mov_c["precio"] is None
    assert "V70H" in mov_v["notas"] and "V70" in mov_c["notas"]


def test_venta_con_cria_reparte_precio(client, db_file):
    _sync(client, {"animal_tag": "V70", "precio": 7500000, "precio_cria": 1500000,
                   "vender_cria": True, "cria_tag": "V70H"}, "v2")
    assert _venta(db_file, "V70")[1]["precio"] == 6000000
    assert _venta(db_file, "V70H")[1]["precio"] == 1500000
    # Reenvío (otro id_local, mismo día) no duplica ninguna de las dos.
    _sync(client, {"animal_tag": "V70", "precio": 7500000, "vender_cria": True}, "v3")
    assert _venta(db_file, "V70")[2] == 1
    assert _venta(db_file, "V70H")[2] == 1


def test_venta_sin_casilla_no_vende_cria(client, db_file):
    _sync(client, {"animal_tag": "V70", "precio": 7500000}, "v4")
    assert _venta(db_file, "V70")[0] == "VENDIDO"
    assert _venta(db_file, "V70H")[0] == "ACTIVO"


def test_venta_con_casilla_sin_cria_solo_vende_vaca(client, db_file):
    _sync(client, {"animal_tag": "V80", "precio": 5000000, "vender_cria": True}, "v5")
    est, mov, _ = _venta(db_file, "V80")
    assert est == "VENDIDO" and mov["precio"] == 5000000


def test_cria_ajena_no_se_vende(client, db_file):
    # Un arete de cría que no es de esa vaca se ignora y se busca la propia.
    _sync(client, {"animal_tag": "V80", "precio": 5000000, "vender_cria": True, "cria_tag": "V70H"}, "v6")
    assert _venta(db_file, "V70H")[0] == "ACTIVO"


def test_aviso_retiro_de_la_cria(db_file):
    d = Database(db_file)
    try:
        cid = d.resolve_animal("V70H")
        d.execute("INSERT INTO tratamientos (animal_id, fecha, producto, fecha_fin_retiro_carne) "
                  "VALUES (?, ?, 'Ivermectina', ?)", (cid, _hace(8), _hace(-30)))
        hoy = date.today().isoformat()
        avisos = avisos_al_guardar(d, "venta", "V70", hoy, {"vender_cria": True})
        assert any("V70H" in a and "retiro" in a for a in avisos)
        assert not avisos_al_guardar(d, "venta", "V70", hoy, {})
    finally:
        d.close()


def test_cria_activa_al_pie_api(client, db_file):
    r = client.get("/api/cria-activa?al_pie=1&vaca=V70").get_json()
    assert r["encontrada"] and r["cria_tag"] == "V70H"


def test_vaca_seca_no_ofrece_ni_vende_la_cria(client, db_file):
    # Vaca secada después del parto: la cría ya no está al pie aunque no
    # tenga destete registrado (caso A035 de Jaime).
    d = Database(db_file)
    try:
        d.registrar_secado("V70", fecha=_hace(10))
    finally:
        d.close()
    assert client.get("/api/cria-activa?al_pie=1&vaca=V70").get_json()["encontrada"] is False
    # Destete y Secado siguen viendo la cría sin destetar.
    assert client.get("/api/cria-activa?vaca=V70").get_json()["encontrada"] is True
    _sync(client, {"animal_tag": "V70", "precio": 5000000, "vender_cria": True}, "v7")
    assert _venta(db_file, "V70")[0] == "VENDIDO"
    assert _venta(db_file, "V70H")[0] == "ACTIVO"


def test_cria_grande_sin_destetar_sigue_al_pie(db_file):
    # Sin límite de edad: si la vaca no se ha preñado la cría sigue al pie
    # pasado el año (Jaime, 2026-11-28).
    d = Database(db_file)
    try:
        d.registrar_animal("V90", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2018-01-01")
        d.registrar_parto(vaca_tag="V90", fecha=_hace(400), sexo_cria="MACHO", id_cria_tag="V90M")
        assert d.cria_al_pie_de_madre("V90")["tag"] == "V90M"
    finally:
        d.close()
