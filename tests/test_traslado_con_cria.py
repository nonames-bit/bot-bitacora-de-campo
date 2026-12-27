"""Casilla "¿Mover también la cría?" de Registrar > Traslado.

Con payload.mover_cria, además de la vaca se mueve su cría al pie (activa,
sin destetar y la madre sin secar después del parto) al mismo potrero:
cada una queda con su propio traslado.
"""
from datetime import date, timedelta

import pytest

flask = pytest.importorskip("flask", reason="Flask no instalado")

from src.db.database import Database
from src.pwa.app import crear_app


def _hace(dias):
    return (date.today() - timedelta(days=dias)).isoformat()


@pytest.fixture
def db_file(tmp_path):
    ruta = str(tmp_path / "bitacora_traslado_cria.db")
    d = Database(ruta)
    d.create_tables()
    for pot in ("ORDENO", "OLEGARIO I", "LEVANTE"):
        d.resolve_potrero(pot, crear=True)
    d.registrar_animal("V64", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2019-01-01",
                       potrero="ORDENO")
    d.registrar_parto(vaca_tag="V64", fecha=_hace(70), sexo_cria="MACHO", id_cria_tag="V64M")
    d.execute("UPDATE animales SET potrero_id = ? WHERE id_animal = ?",
              (d.potrero_id("ORDENO"), d.resolve_animal("V64M")))
    d.registrar_animal("V80", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2020-01-01",
                       potrero="ORDENO")
    d.close()
    return ruta


@pytest.fixture
def client(db_file):
    app = crear_app(db_file, password="clave-de-prueba")
    app.config.update({"TESTING": True})
    c = app.test_client()
    c.post("/login", data={"password": "clave-de-prueba"})
    return c


def _sync(client, payload, id_local):
    r = client.post("/api/sync", json={"eventos": [
        {"tipo": "traslado", "id_local": id_local, "fecha": date.today().isoformat(),
         "payload": payload}]})
    assert r.status_code == 200
    assert r.get_json()["errores"] == []


def _estado(db_file, tag):
    d = Database(db_file)
    try:
        aid = d.resolve_animal(tag)
        pot = d.query_one("SELECT p.nombre FROM animales a LEFT JOIN potreros p "
                          "ON p.id = a.potrero_id WHERE a.id_animal = ?", (aid,))
        tr = d.query("SELECT potrero_origen, potrero_destino, motivo FROM traslados "
                         "WHERE animal_id = ?", (aid,))
        return (pot["nombre"] if pot else None), [dict(t) for t in tr], d
    finally:
        d.close()


def _payload(**extra):
    p = {"animal_tag": "V64", "potrero_origen": "ORDENO", "potrero_destino": "OLEGARIO I",
         "motivo": "Rotación"}
    p.update(extra)
    return p


def test_mover_cria_traslada_las_dos(client, db_file):
    _sync(client, _payload(mover_cria=True, cria_tag="V64M"), "t1")
    pot_v, tr_v, _ = _estado(db_file, "V64")
    pot_c, tr_c, _ = _estado(db_file, "V64M")
    assert pot_v == "OLEGARIO I" and pot_c == "OLEGARIO I"
    assert len(tr_v) == 1 and len(tr_c) == 1
    assert "V64" in tr_c[0]["motivo"] and "Rotación" in tr_c[0]["motivo"]
    # Reenvío (otro id_local, mismo día) no duplica ninguno.
    _sync(client, _payload(mover_cria=True), "t2")
    assert len(_estado(db_file, "V64")[1]) == 1
    assert len(_estado(db_file, "V64M")[1]) == 1


def test_sin_casilla_solo_se_mueve_la_vaca(client, db_file):
    _sync(client, _payload(), "t3")
    assert _estado(db_file, "V64")[0] == "OLEGARIO I"
    assert _estado(db_file, "V64M")[0] == "ORDENO"


def test_sin_senal_el_servidor_busca_la_cria(client, db_file):
    # Offline no se sabe el arete de la cría: llega solo mover_cria.
    _sync(client, _payload(mover_cria=True), "t4")
    assert _estado(db_file, "V64M")[0] == "OLEGARIO I"


def test_vaca_sin_cria_con_casilla_solo_se_mueve_ella(client, db_file):
    _sync(client, {"animal_tag": "V80", "potrero_destino": "OLEGARIO I", "mover_cria": True}, "t5")
    assert _estado(db_file, "V80")[0] == "OLEGARIO I"
    assert _estado(db_file, "V64M")[0] == "ORDENO"


def test_cria_ajena_no_se_mueve(client, db_file):
    _sync(client, {"animal_tag": "V80", "potrero_destino": "LEVANTE", "mover_cria": True,
                   "cria_tag": "V64M"}, "t6")
    assert _estado(db_file, "V64M")[0] == "ORDENO"


def test_vaca_seca_no_mueve_la_cria(client, db_file):
    d = Database(db_file)
    try:
        d.registrar_secado("V64", fecha=_hace(5))
    finally:
        d.close()
    _sync(client, _payload(mover_cria=True), "t7")
    assert _estado(db_file, "V64")[0] == "OLEGARIO I"
    assert _estado(db_file, "V64M")[0] == "ORDENO"


def test_origen_de_la_cria_es_su_potrero(client, db_file):
    d = Database(db_file)
    try:
        d.execute("UPDATE animales SET potrero_id = ? WHERE id_animal = ?",
                  (d.potrero_id("LEVANTE"), d.resolve_animal("V64M")))
        lev = d.potrero_id("LEVANTE")
    finally:
        d.close()
    _sync(client, _payload(mover_cria=True), "t8")
    tr = _estado(db_file, "V64M")[1]
    assert tr[0]["potrero_origen"] == lev
