"""GPS sin señal (Jaime, 2026-12-28): los puntos llevan la hora del celular,
los de ±1000 m (antena/wifi) no se guardan ni se dibujan, y el dueño en la
app Android vuelve a mandar puntos mientras la app está abierta."""
import json
from datetime import date
from pathlib import Path

from src.db.database import Database
from src.engine.informe_rondas import informe_rondas_dia
from src.pwa.app import crear_app

_WKT = "POLYGON((-74.07 3.39, -74.06 3.39, -74.06 3.40, -74.07 3.40, -74.07 3.39))"
JS = Path(__file__).resolve().parents[1] / "src" / "pwa" / "static" / "js"


def _setup(tmp_path):
    db_path = str(tmp_path / "b.db")
    db = Database(db_path).create_tables()
    pid = db.registrar_potrero(nombre="La Loma", area_has=5.0)
    db.execute(
        "UPDATE potreros SET geom_wkt_4326 = ?, centroide_lat = 3.395, centroide_lon = -74.065 WHERE id = ?",
        (_WKT, pid),
    )
    db.close()
    u_path = str(tmp_path / "users.json")
    with open(u_path, "w", encoding="utf-8") as f:
        json.dump([{"user_id": 1, "nombre": "Duenio", "rol": "OWNER", "pin": "1234"}], f)
    app = crear_app(db_path, users_file=u_path, password="x")
    app.config.update({"TESTING": True})
    c = app.test_client()
    c.post("/login", data={"pin": "1234"})
    return c, db_path


def _puntos(db_path):
    db = Database(db_path)
    try:
        return [dict(r) for r in db.query("SELECT hora, precision_m FROM telemetria_gps ORDER BY id")]
    finally:
        db.close()


def test_ping_guarda_la_hora_del_celular(tmp_path):
    c, db_path = _setup(tmp_path)
    hoy = date.today().isoformat()
    r = c.post("/api/telemetria/ping", json={"lat": 3.395, "lon": -74.065, "precision_m": 8,
                                              "fecha": hoy, "hora": "07:30:00"})
    assert r.get_json()["ok"]
    assert _puntos(db_path) == [{"hora": "07:30:00", "precision_m": 8.0}]


def test_punto_de_1000_m_no_se_guarda(tmp_path):
    c, db_path = _setup(tmp_path)
    r = c.post("/api/telemetria/ping", json={"lat": 3.395, "lon": -74.065, "precision_m": 1000})
    assert r.get_json().get("ignorado")
    assert _puntos(db_path) == []


def test_puntos_imprecisos_viejos_no_salen_en_rutas_ni_informe(tmp_path):
    _c, db_path = _setup(tmp_path)
    hoy = date.today().isoformat()
    db = Database(db_path)
    for hora, acc in (("06:29:00", 10), ("12:22:00", 1000)):
        db.execute(
            "INSERT INTO telemetria_gps (user_id, usuario_nombre, rol, fecha, hora, lat, lon, precision_m) "
            "VALUES (1, 'Duenio', 'OWNER', ?, ?, 3.395, -74.065, ?)", (hoy, hora, acc))
    rutas = db.resumen_rutas_operarios(fecha=hoy)
    assert rutas[0]["hora_fin"] == "06:29:00"
    inf = informe_rondas_dia(db, fecha=hoy)
    assert "12:22" not in json.dumps(inf)
    db.close()


def test_app_android_solo_calla_la_pagina_si_la_app_rastrea():
    gps = (JS / "40-ayuda-gps-mapa.js").read_text(encoding="utf-8")
    assert "window.__gpsNativoActivo === true" in gps
    rbac = (JS / "52-offline-rbac.js").read_text(encoding="utf-8")
    assert "window.__gpsNativoActivo = esOperario || !app.rastreo" in rbac
