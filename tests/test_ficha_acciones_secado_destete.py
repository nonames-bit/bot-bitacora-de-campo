"""Botones Secado y Destete en "Acciones rápidas" de la ficha (Jaime,
2026-11-28): solo aparecen cuando tienen sentido y llevan el prellenado."""
from datetime import date, timedelta

import pytest

from src.db.database import Database
from src.engine.dashboard_data import datos_ficha_animal


def _hace(dias):
    return (date.today() - timedelta(days=dias)).isoformat()


@pytest.fixture
def db(tmp_path):
    d = Database(str(tmp_path / "acciones.db"))
    d.create_tables()
    d.registrar_animal("V1", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2019-01-01")
    d.registrar_parto(vaca_tag="V1", fecha=_hace(150), sexo_cria="MACHO", id_cria_tag="C1")
    d.registrar_animal("NOV", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_hace(500))
    d.registrar_animal("TORO", sexo="Macho", estado="ACTIVO", fecha_nacimiento="2019-01-01")
    yield d
    d.close()


def _acc(db, tag):
    return datos_ficha_animal(db, tag)["acciones_manga"]


def test_vaca_parida_con_cria(db):
    acc = _acc(db, "V1")
    assert acc["secar"] is True
    assert acc["destete"] == {"vaca": "V1", "cria": "C1"}


def test_cria_sin_destetar_ofrece_destete_con_su_madre(db):
    acc = _acc(db, "C1")
    assert acc["secar"] is False
    assert acc["destete"] == {"vaca": "V1", "cria": "C1"}


def test_novilla_y_toro_sin_botones(db):
    for tag in ("NOV", "TORO"):
        assert _acc(db, tag) == {"secar": False, "destete": None}


def test_despues_de_secar_y_destetar_ya_no_salen(db):
    db.registrar_secado("V1", fecha=_hace(1))
    db.registrar_destete("C1", fecha=_hace(1))
    assert _acc(db, "V1") == {"secar": False, "destete": None}
    assert _acc(db, "C1")["destete"] is None


def test_vaca_seca_sigue_ofreciendo_destete_de_la_cria(db):
    db.registrar_secado("V1", fecha=_hace(1))
    acc = _acc(db, "V1")
    assert acc["secar"] is False
    assert acc["destete"] == {"vaca": "V1", "cria": "C1"}


def test_cria_vieja_sin_destete_registrado_no_cuenta(db):
    db.registrar_animal("V2", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2015-01-01")
    db.registrar_parto(vaca_tag="V2", fecha=_hace(1000), sexo_cria="HEMBRA", id_cria_tag="VIEJA")
    assert _acc(db, "V2")["destete"] is None
    assert _acc(db, "VIEJA")["destete"] is None


def test_animal_vendido_sin_acciones(db):
    db.execute("UPDATE animales SET estado = 'VENDIDO' WHERE tag = 'V1'")
    assert _acc(db, "V1") == {"secar": False, "destete": None}
