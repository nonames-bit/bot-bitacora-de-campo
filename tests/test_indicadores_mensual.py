"""Gráficas mes a mes de Indicadores (Jaime, 2026-11-30): leche, preñez,
peso y partos de los últimos 12 meses. Se piden aparte (/api/indicadores/mensual)
solo cuando se toca "Ver gráficas mes a mes"."""
import json
from datetime import date

import pytest

from src.db.database import Database
from src.engine.indicadores import _ultimos_meses, series_mensuales
from src.pwa.app import crear_app

HOY = date(2026, 11, 30)


@pytest.fixture
def db(tmp_path):
    base = Database(str(tmp_path / "men.db"))
    base.create_tables()
    yield base
    base.close()


def _serie(res, k):
    return next(s for s in res["series"] if s["k"] == k)


def _mes(res, k_mes):
    return [m["k"] for m in res["meses"]].index(k_mes)


def test_doce_meses_calendario():
    meses = _ultimos_meses(HOY)
    assert len(meses) == 12
    assert meses[0] == (date(2025, 12, 1), date(2025, 12, 31))
    assert meses[-1] == (date(2026, 11, 1), date(2026, 11, 30))
    assert _ultimos_meses(date(2026, 3, 10))[-1] == (date(2026, 3, 1), date(2026, 3, 10))


def test_hato_vacio_todo_sin_datos(db):
    res = series_mensuales(db, HOY)
    assert not res.get("errores")
    assert [s["k"] for s in res["series"]] == ["leche", "prenez", "peso", "partos"]
    assert res["meses"][0]["corto"] == "Dic" and res["meses"][-1]["largo"] == "Noviembre 2026"
    for k in ("leche", "prenez", "peso"):
        assert all(v["v"] is None for v in _serie(res, k)["valores"])
    assert all(v["v"] == 0 for v in _serie(res, "partos")["valores"])


def test_leche_por_vaca_en_ordeno(db):
    # Dos vacas paridas en agosto; una vendida en octubre.
    for tag in ("V1", "V2"):
        db.registrar_animal(tag, sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2020-01-01")
        db.registrar_parto(tag, fecha="2026-08-01", sexo_cria="Macho")
    db.registrar_movimiento("V2", fecha="2026-10-05", tipo_movimiento="VENTA")
    for dia in ("2026-09-10", "2026-09-20"):
        db.registrar_produccion_leche(fecha=dia, litros=24)
    db.registrar_produccion_leche(fecha="2026-10-20", litros=13)
    res = series_mensuales(db, HOY)
    leche = _serie(res, "leche")
    sep = leche["valores"][_mes(res, "2026-09")]
    assert sep["v"] == 12.0 and sep["n"] == 2  # 24 L al día entre 2 vacas
    assert "48 L en 2 días" in sep["detalle"]
    octu = leche["valores"][_mes(res, "2026-10")]
    assert octu["v"] == 13.0 and octu["n"] == 1  # V2 ya se había vendido
    assert leche["valores"][_mes(res, "2026-07")]["v"] is None
    assert leche["meta"] == 6 and leche["ambar"] == 5


def test_leche_no_cuenta_vaca_secada(db):
    db.registrar_animal("V1", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2020-01-01")
    db.registrar_animal("V2", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2020-01-01")
    db.registrar_parto("V1", fecha="2026-06-01", sexo_cria="Macho")
    db.registrar_parto("V2", fecha="2026-06-01", sexo_cria="Macho")
    db.registrar_secado("V2", fecha="2026-08-01")
    db.registrar_produccion_leche(fecha="2026-09-15", litros=10)
    res = series_mensuales(db, HOY)
    assert _serie(res, "leche")["valores"][_mes(res, "2026-09")]["n"] == 1


def test_prenez_por_mes_del_servicio(db):
    for tag in ("V1", "V2", "V3"):
        db.registrar_animal(tag, sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2020-01-01")
        db.registrar_parto(tag, fecha="2026-01-01", sexo_cria="Macho")
    # Mayo: V1 preñada (palpada), V2 vacía (repitió en junio).
    db.registrar_servicio("V1", fecha="2026-05-05")
    db.registrar_diagnostico("V1", fecha="2026-07-05", resultado="PREÑADA")
    db.registrar_servicio("V2", fecha="2026-05-10")
    db.registrar_servicio("V2", fecha="2026-06-01")
    # Noviembre: servida y todavía sin palpar.
    db.registrar_servicio("V3", fecha="2026-11-10")
    res = series_mensuales(db, HOY)
    pre = _serie(res, "prenez")
    mayo = pre["valores"][_mes(res, "2026-05")]
    assert mayo["v"] == 50 and mayo["n"] == 2 and not mayo.get("pendiente")
    nov = pre["valores"][_mes(res, "2026-11")]
    assert nov["v"] is None and nov["pendiente"] is True
    assert "sin palpar" in nov["detalle"]
    assert pre["valores"][_mes(res, "2026-03")]["v"] is None


def test_peso_levante_por_mes(db):
    db.registrar_animal("L1", sexo="Macho", estado="ACTIVO", fecha_nacimiento="2025-11-01")
    db.registrar_pesaje("L1", fecha="2026-07-01", peso_kg=200)
    db.registrar_pesaje("L1", fecha="2026-08-31", peso_kg=230)  # 30 kg en 61 días
    db.registrar_animal("A1", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2018-01-01")
    db.registrar_pesaje("A1", fecha="2026-07-01", peso_kg=450)
    db.registrar_pesaje("A1", fecha="2026-08-31", peso_kg=470)  # adulta: no cuenta
    res = series_mensuales(db, HOY)
    peso = _serie(res, "peso")
    ago = peso["valores"][_mes(res, "2026-08")]
    assert ago["v"] == round(30 * 1000 / 61) and ago["n"] == 1
    assert peso["valores"][_mes(res, "2026-07")]["v"] is None


def test_partos_sin_abortos(db):
    db.registrar_animal("V1", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2020-01-01")
    db.registrar_animal("V2", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2020-01-01")
    db.registrar_parto("V1", fecha="2026-04-03", sexo_cria="Macho")
    db.registrar_parto("V2", fecha="2026-04-20", sexo_cria="Hembra", tipo_evento="ABORTO")
    res = series_mensuales(db, HOY)
    assert _serie(res, "partos")["valores"][_mes(res, "2026-04")]["v"] == 1


def test_api_solo_owner_y_admin(tmp_path):
    db_path = str(tmp_path / "api.db")
    users = tmp_path / "users.json"
    users.write_text(json.dumps([{"user_id": 1, "username": "o", "rol": "OWNER"},
                                 {"user_id": 2, "username": "t", "rol": "TRABAJADOR"}]), encoding="utf-8")
    base = Database(db_path)
    base.create_tables()
    base.close()
    client = crear_app(db_path=db_path, users_file=str(users)).test_client()
    with client.session_transaction() as s:
        s.update(autenticado=True, user_id=2, rol="TRABAJADOR")
    assert client.get("/api/indicadores/mensual").status_code == 403
    with client.session_transaction() as s:
        s.update(autenticado=True, user_id=1, rol="OWNER")
    r = client.get("/api/indicadores/mensual")
    assert r.status_code == 200
    d = r.get_json()
    assert len(d["meses"]) == 12 and len(d["series"]) == 4
