"""Evaluación de palpadores (aciertos comprobados) e inseminadores (cada servicio una vez)."""
from datetime import date, timedelta

import pytest

from src.db.database import Database
from src.engine.dashboard_data import _evaluacion_palpadores

HOY = date.today()


def _d(dias: int) -> str:
    return (HOY + timedelta(days=dias)).isoformat()


@pytest.fixture
def db(tmp_path):
    d = Database(str(tmp_path / "t.db")).create_tables()
    yield d
    d.close()


def _vaca(db, tag, estado="ACTIVO"):
    db.registrar_animal(tag, sexo="Hembra", estado=estado, fecha_nacimiento=_d(-2500))


def _ev(db):
    return {e["responsable"]: e for e in _evaluacion_palpadores(db, HOY)}


def test_preñada_confirmada_por_parto_y_vacia_que_pario_es_error(db):
    _vaca(db, "A1")
    db.registrar_servicio("A1", fecha=_d(-400), tipo_servicio="IA", inseminador="Sebas")
    db.registrar_diagnostico("A1", fecha=_d(-340), resultado="PREÑADA", dias_gestacion=60, responsable="Dr. Ruiz")
    db.registrar_parto("A1", fecha=_d(-120), sexo_cria="HEMBRA", id_cria_tag="A1-1")
    _vaca(db, "A2")
    db.registrar_servicio("A2", fecha=_d(-400), tipo_servicio="IA", inseminador="Sebas")
    db.registrar_diagnostico("A2", fecha=_d(-330), resultado="VACIA", responsable="Pipe")
    db.registrar_parto("A2", fecha=_d(-120), sexo_cria="MACHO", id_cria_tag="A2-1")
    ev = _ev(db)
    assert ev["Dr. Ruiz"]["confirmadas"] == 1 and ev["Dr. Ruiz"]["errores"] == 0
    assert ev["Dr. Ruiz"]["pct_acierto"] == 100.0
    assert ev["Pipe"]["errores"] == 1 and ev["Pipe"]["confirmadas"] == 0
    assert ev["Pipe"]["lista_errores"][0]["tag"] == "A2"
    assert "parió" in ev["Pipe"]["lista_errores"][0]["motivo"]


def test_preñada_y_luego_servida_sin_aborto_es_error_reciente_queda_pendiente(db):
    _vaca(db, "B1")
    db.registrar_diagnostico("B1", fecha=_d(-200), resultado="PREÑADA", responsable="Pipe")
    db.registrar_servicio("B1", fecha=_d(-150), tipo_servicio="IA", inseminador="Sebas")
    _vaca(db, "B2")
    db.registrar_diagnostico("B2", fecha=_d(-30), resultado="PREÑADA", responsable="Pipe")
    _vaca(db, "B3")
    db.registrar_diagnostico("B3", fecha=_d(-300), resultado="VACIA", responsable="Pipe")
    ev = _ev(db)["Pipe"]
    assert ev["palpaciones"] == 3
    assert ev["errores"] == 1 and "servir" in ev["lista_errores"][0]["motivo"]
    assert ev["pendientes"] == 1           # B2: aún no se sabe
    assert ev["confirmadas"] == 1          # B3: 300 días sin parir y sigue en la finca


def test_aborto_en_medio_no_es_error_del_palpador(db):
    _vaca(db, "C1")
    db.registrar_diagnostico("C1", fecha=_d(-200), resultado="PREÑADA", responsable="Dr. Ruiz")
    db.registrar_parto("C1", fecha=_d(-170), tipo_evento="ABORTO")
    db.registrar_servicio("C1", fecha=_d(-120), tipo_servicio="IA", inseminador="Sebas")
    assert _ev(db)["Dr. Ruiz"]["errores"] == 0


def test_sin_responsable_se_agrupa_aparte_y_va_al_final(db):
    _vaca(db, "D1")
    db.registrar_diagnostico("D1", fecha=_d(-10), resultado="VACIA")
    db.registrar_diagnostico("D1", fecha=_d(-5), resultado="VACIA", responsable="Pipe")
    out = _evaluacion_palpadores(db, HOY)
    assert [e["responsable"] for e in out] == ["Pipe", "Sin anotar"]


def test_inseminador_no_cuenta_dos_veces_la_misma_preñez(db):
    _vaca(db, "E1")
    # Primer servicio falla (repitió), el segundo preña; una sola palpación al final.
    db.registrar_servicio("E1", fecha=_d(-120), tipo_servicio="IA", inseminador="sebas")
    db.registrar_servicio("E1", fecha=_d(-99), tipo_servicio="IA", inseminador="Sebas")
    db.registrar_diagnostico("E1", fecha=_d(-30), resultado="PREÑADA", dias_gestacion=69)
    sebas = next(e for e in db.evaluar_inseminadores() if e["inseminador"].upper() == "SEBAS")
    assert sebas["total_ias"] == 2
    assert sebas["prenadas"] == 1 and sebas["vacias"] == 1
    assert sebas["tasa_concepcion_pct"] == 50.0


def test_anotar_quien_palpo_un_diagnostico_viejo(tmp_path):
    import json

    from src.pwa.app import crear_app
    db_path = str(tmp_path / "api.db")
    base = Database(db_path).create_tables()
    _vaca(base, "F1")
    did = base.registrar_diagnostico("F1", fecha=_d(-3), resultado="VACIA")
    sid = base.registrar_servicio("F1", fecha=_d(-1), tipo_servicio="IA")
    base.close()
    users = tmp_path / "users.json"
    users.write_text(json.dumps([{"user_id": 1, "username": "o", "rol": "OWNER"},
                                 {"user_id": 2, "username": "t", "rol": "TRABAJADOR"}]))
    client = crear_app(db_path=db_path, users_file=str(users)).test_client()
    with client.session_transaction() as s:
        s.update(autenticado=True, user_id=2, rol="TRABAJADOR")
    assert client.post("/api/tecnico-evento", json={"tipo": "diagnostico", "id": did, "nombre": "X"}).status_code == 403
    with client.session_transaction() as s:
        s.update(autenticado=True, user_id=1, rol="OWNER")
    assert client.post("/api/tecnico-evento", json={"tipo": "diagnostico", "id": did, "nombre": " Dr. Ruiz "}).get_json()["ok"]
    assert client.post("/api/tecnico-evento", json={"tipo": "servicio", "id": sid, "nombre": "Sebas"}).get_json()["ok"]
    assert client.post("/api/tecnico-evento", json={"tipo": "animales", "id": 1, "nombre": "x"}).status_code == 400
    base = Database(db_path)
    assert base.query_one("SELECT responsable FROM diagnosticos_gestacion WHERE id = ?", (did,))["responsable"] == "Dr. Ruiz"
    assert base.query_one("SELECT inseminador FROM servicios WHERE id = ?", (sid,))["inseminador"] == "Sebas"
    base.close()
