"""Estado de lactancia único (engine/lactancia.py): lote de ordeño, secados,
pausas y partos imposibles; y que ficha, lista Secar y recibo coincidan."""
from datetime import date, timedelta

import pytest

from src.db.database import Database
from src.engine.dashboard_data import _calcular_novillas_entoradas, datos_ficha_animal
from src.engine.lactancia import estados_lactancia
from src.engine.tareas import datos_tareas
from src.pwa.app import crear_app

HOY = date.today()


def _d(dias: int) -> str:
    return (HOY + timedelta(days=dias)).isoformat()


@pytest.fixture
def db(tmp_path):
    d = Database(str(tmp_path / "l.db")).create_tables()
    yield d
    d.close()


def _vaca(db, tag, potrero=None, parto=None, edad=2000):
    db.registrar_animal(tag, sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-edad), potrero=potrero)
    if parto is not None:
        db.registrar_parto(tag, fecha=_d(-parto), sexo_cria="Macho")


def _pid(db, nombre):
    return db.query_one("SELECT id FROM potreros WHERE nombre = ?", (nombre,))["id"]


def _estado(db, tag):
    aid = db.query_one("SELECT id_animal FROM animales WHERE tag = ?", (tag,))["id_animal"]
    return estados_lactancia(db, HOY).get(aid)


def test_secado_confirmado_pausa_y_regla_vieja_sin_lote(db):
    _vaca(db, "S", parto=100)
    db.registrar_secado("S", fecha=_d(-3))
    _vaca(db, "J", parto=100)
    _vaca(db, "V", parto=400)
    _vaca(db, "P", parto=60)
    db.registrar_pausa_ordeno("P", fecha_inicio=_d(-2))
    assert _estado(db, "S")["estado"] == "SECA" and _estado(db, "S")["confirmado"]
    assert _estado(db, "J")["estado"] == "EN_ORDENO"  # sin lote conocido: < 300 DEL
    assert _estado(db, "V")["estado"] == "SECA"
    assert _estado(db, "P")["estado"] == "PAUSADA"
    assert db.resumen_ordeno() == {"en_ordeno": 2, "en_pausa": 1, "ordenandose": 1}


def test_parto_imposible_en_ternera_se_ignora_y_avisa(db):
    _vaca(db, "A033", parto=None)
    db.registrar_animal("A048", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-240), madre_tag="A033")
    db.registrar_parto("A048", fecha=_d(-30), sexo_cria="Macho")
    assert _estado(db, "A048") is None
    f = datos_ficha_animal(db, "A048")
    assert f["ultimo_parto"] is None and "A033" in f["aviso_datos"]
    assert "Vaca" not in f["estado_fisiologico"]["titulo"]
    t = datos_tareas(db, HOY)
    assert "A048" not in {x["tag"] for x in t["servir"]}


def test_sync_no_guarda_parto_de_ternera(tmp_path):
    ruta = str(tmp_path / "s.db")
    d = Database(ruta).create_tables()
    d.registrar_animal("T7", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-210))
    d.close()
    app = crear_app(ruta, password="clave")
    app.config.update({"TESTING": True})
    c = app.test_client()
    c.post("/login", data={"password": "clave"})
    r = c.post("/api/sync", json={"eventos": [{"tipo": "parto", "fecha": HOY.isoformat(), "id_local": "x1",
                                              "payload": {"vaca_tag": "T7", "sexo_cria": "Macho"}}]}).get_json()
    assert r["procesados"] == 0 and "x1" in r["ids_ok"] and "T7" in r["errores"][0]
    d = Database(ruta)
    assert d.query_one("SELECT COUNT(*) n FROM partos")["n"] == 0
    d.close()


def test_api_marcar_potrero_ordeno(tmp_path):
    ruta = str(tmp_path / "p.db")
    d = Database(ruta).create_tables()
    d.registrar_potrero(nombre="LA LOMA", codigo="P1")
    pid = d.query_one("SELECT id FROM potreros")["id"]
    d.close()
    app = crear_app(ruta, password="clave")
    app.config.update({"TESTING": True})
    c = app.test_client()
    c.post("/login", data={"password": "clave"})
    assert c.post(f"/api/potrero/{pid}/ordeno", json={"valor": True}).get_json()["ok"]
    assert c.post(f"/api/potrero/{pid}/ordeno", json={"valor": "x"}).status_code == 400
    d = Database(ruta)
    assert d.query_one("SELECT ordeno FROM potreros")["ordeno"] == 1
    d.close()


def test_novillas_entoradas_solo_edad_real_de_primer_parto():
    filas = []
    for tag, meses_nac, parto_hace in (("PRIMERIZA", 30, 20), ("VIEJA_SIN_HISTORIA", 81, 3), ("TERNERA", 8, 30)):
        filas.append({"tag": tag, "nombre": "", "fecha_nacimiento": _d(-int(meses_nac * 30.44) - parto_hace),
                      "primer_parto": _d(-parto_hace), "ult_parto": _d(-parto_hace), "n_partos": 1,
                      "ult_diag_res": None, "ult_diag_fecha": None, "dias_gestacion": None,
                      "ult_serv_fecha": None, "tiene_prog_ia": 0})
    tags = {x["tag"] for x in _calcular_novillas_entoradas(filas, HOY)}
    assert tags == {"PRIMERIZA"}


def test_mover_de_potrero_no_la_seca(db):
    """Jaime 2026-12-27: el estado cambia solo con lo que se anota. Moverla
    de potrero (dentro o fuera del lote de ordeño) no la pone seca."""
    db.registrar_potrero(nombre="ORDENO SANTA MARTHA", codigo="P1")
    db.registrar_potrero(nombre="OLEGARIO I", codigo="P2")
    _vaca(db, "V075", "ORDENO SANTA MARTHA", parto=162)
    assert _estado(db, "V075")["estado"] == "EN_ORDENO"
    db.registrar_traslado("V075", potrero_destino="OLEGARIO I", fecha=_d(0))
    assert _estado(db, "V075")["estado"] == "EN_ORDENO"
    db.registrar_pausa_ordeno("V075", fecha_inicio=_d(0), motivo="Con la cría")
    e = _estado(db, "V075")
    assert e["estado"] == "PAUSADA" and "A toda leche" in e["motivo"]
    db.registrar_secado("V075", fecha=_d(0))
    assert _estado(db, "V075")["estado"] == "SECA" and _estado(db, "V075")["confirmado"]


def test_un_anio_sin_secado_se_supone_seca(db):
    db.registrar_potrero(nombre="ORDENO", codigo="P1")
    _vaca(db, "LARGA", "ORDENO", parto=330)
    _vaca(db, "VIEJA", "ORDENO", parto=513)
    assert _estado(db, "LARGA")["estado"] == "EN_ORDENO"
    e = _estado(db, "VIEJA")
    assert e["estado"] == "SECA" and not e["confirmado"]
    t = datos_tareas(db, HOY)
    secar = {f["tag"] for f in t["secar"]}
    assert "LARGA" in secar and "VIEJA" not in secar


def test_ficha_usa_la_misma_regla(db):
    db.registrar_potrero(nombre="OLEGARIO II", codigo="P2")
    _vaca(db, "A015", "OLEGARIO II", parto=513)
    _vaca(db, "FUERA", "OLEGARIO II", parto=120)
    f = datos_ficha_animal(db, "A015")
    assert f["lactancia"]["estado"] == "Seca" and not f["lactancia"]["estado_confirmado"]
    assert f["estado_fisiologico"]["badge"] == "Seca (calculado)"
    assert datos_ficha_animal(db, "FUERA")["lactancia"]["estado"] == "En ordeño"


def test_estructura_hato_vp_vs_por_lo_anotado(db):
    from src.engine.query.helpers import calcular_estructura_hato_sg
    db.registrar_potrero(nombre="OLEGARIO II", codigo="P2")
    _vaca(db, "A015", "OLEGARIO II", parto=513)
    _vaca(db, "FRESCA_FUERA", "OLEGARIO II", parto=40)
    _vaca(db, "SECADA", "OLEGARIO II", parto=200)
    db.registrar_secado("SECADA", fecha=_d(-5))
    est = calcular_estructura_hato_sg(db, HOY)
    filas = {f["categoria"]: f["n"] for f in est["filas"]}
    assert filas.get("Vaca parida") == 1 and filas.get("Vaca seca") == 2


def test_resumen_por_potrero_grupos(db):
    """Jaime 2026-12-27: dando leche, con cría (a toda leche), horras (sin
    cría y sin ordeño) y secas con cría al pie; cada animal en un solo grupo."""
    from src.engine.dashboard_data import listado_potreros
    db.registrar_potrero(nombre="OLEGARIO I", codigo="P1")
    _vaca(db, "LECHE", "OLEGARIO I", parto=60)
    _vaca(db, "TODA", "OLEGARIO I", parto=162)
    db.registrar_pausa_ordeno("TODA", fecha_inicio=_d(-1))
    _vaca(db, "HORRA", "OLEGARIO I", parto=200)
    db.registrar_secado("HORRA", fecha=_d(-10))
    _vaca(db, "SECACRIA", "OLEGARIO I", parto=250)
    db.registrar_secado("SECACRIA", fecha=_d(-5))
    db.registrar_animal("CRIA1", sexo="Macho", estado="ACTIVO", fecha_nacimiento=_d(-250),
                        potrero="OLEGARIO I", madre_tag="SECACRIA")
    _vaca(db, "NOVI", "OLEGARIO I", edad=900)
    d = listado_potreros(db, HOY)
    grupos = {a["tag"]: a["grupo"] for p in d["potreros"] for a in p["animales"]}
    assert grupos["LECHE"] == "leche" and grupos["TODA"] == "cria"
    assert grupos["HORRA"] == "horra" and grupos["SECACRIA"] == "seca_cria"
    assert grupos["NOVI"] == "novilla" and grupos["CRIA1"] == "cria_animal"
    assert [g["clave"] for g in d["grupos"]][:4] == ["leche", "cria", "seca_cria", "horra"]
