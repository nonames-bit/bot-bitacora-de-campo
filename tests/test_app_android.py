"""App Android: código por celular y puntos GPS en segundo plano."""
import json
from datetime import date

import pytest

from src.db.database import Database
from src.pwa.app import crear_app

_WKT = "POLYGON((-74.095 3.405, -74.093 3.405, -74.093 3.407, -74.095 3.407, -74.095 3.405))"


@pytest.fixture
def entorno(tmp_path):
    ruta = str(tmp_path / "bitacora.db")
    d = Database(ruta)
    d.create_tables()
    pid = d.registrar_potrero(nombre="CORRAL", codigo="C1")
    d.execute("UPDATE potreros SET geom_wkt_4326=?, centroide_lat=3.406, centroide_lon=-74.094 WHERE id=?", (_WKT, pid))
    d.close()
    users = [{"user_id": 300, "nombre": "Andres", "rol": "TRABAJADOR", "pin": "7777"}]
    u_path = str(tmp_path / "users.json")
    with open(u_path, "w", encoding="utf-8") as f:
        json.dump(users, f)
    app = crear_app(ruta, users_file=u_path, password="master-password")
    app.config.update({"TESTING": True})
    return app, ruta, u_path


def _token(app):
    c = app.test_client()
    c.post("/login", data={"pin": "7777"})
    r = c.post("/api/dispositivo/token", json={"equipo": "Samsung A14"})
    assert r.status_code == 200
    return r.get_json()["token"]


def test_sin_sesion_no_da_codigo(entorno):
    app, _, _ = entorno
    r = app.test_client().post("/api/dispositivo/token", json={})
    assert r.status_code == 401


def test_lote_con_codigo_guarda_puntos_con_su_hora(entorno):
    app, ruta, _ = entorno
    token = _token(app)
    hoy = date.today().isoformat()
    otro = app.test_client()  # sin sesión: como el servicio de la app
    r = otro.post("/api/telemetria/lote", headers={"Authorization": "Bearer " + token}, json={"puntos": [
        {"lat": 3.4060, "lon": -74.0940, "precision_m": 5, "fecha": hoy, "hora": "06:10:00"},
        {"lat": 3.4061, "lon": -74.0940, "precision_m": 6, "fecha": hoy, "hora": "06:12:00"},
        {"lat": 10.0, "lon": -70.0, "fecha": hoy, "hora": "06:14:00"},  # fuera de la finca
    ]})
    assert r.status_code == 200
    assert r.get_json() == {"ok": True, "recibidos": 3, "guardados": 2, "rastrear": True}
    d = Database(ruta)
    filas = d.query("SELECT user_id, hora, evento_origen, potrero_nombre FROM telemetria_gps ORDER BY hora")
    d.close()
    assert [(f["user_id"], f["hora"], f["evento_origen"], f["potrero_nombre"]) for f in filas] == [
        (300, "06:10:00", "segundo_plano", "CORRAL"), (300, "06:12:00", "segundo_plano", "CORRAL")]


def test_duenos_y_administradores_no_se_rastrean(entorno):
    app, ruta, u_path = entorno
    token = _token(app)
    # La misma persona pasa a ADMIN: sus puntos ya no se guardan y la app apaga el GPS.
    with open(u_path, "w", encoding="utf-8") as f:
        json.dump([{"user_id": 300, "nombre": "Andres", "rol": "ADMIN", "pin": "7777"}], f)
    hoy = date.today().isoformat()
    r = app.test_client().post("/api/telemetria/lote", headers={"Authorization": "Bearer " + token}, json={
        "puntos": [{"lat": 3.4060, "lon": -74.0940, "fecha": hoy, "hora": "06:10:00"}]})
    assert r.get_json() == {"ok": True, "recibidos": 1, "guardados": 0, "rastrear": False}
    d = Database(ruta)
    assert d.query("SELECT id FROM telemetria_gps") == []
    d.close()


def test_lote_con_codigo_malo_o_usuario_borrado(entorno):
    app, _, u_path = entorno
    c = app.test_client()
    r = c.post("/api/telemetria/lote", headers={"Authorization": "Bearer inventado"}, json={"puntos": []})
    assert r.status_code == 401
    token = _token(app)
    with open(u_path, "w", encoding="utf-8") as f:
        json.dump([], f)
    r = c.post("/api/telemetria/lote", headers={"Authorization": "Bearer " + token}, json={"puntos": []})
    assert r.status_code == 401


def test_descarga_sin_apk_avisa(entorno, tmp_path, monkeypatch):
    from src.pwa import app as base
    monkeypatch.setattr(base, "MEDIA_DIR_DEFAULT", str(tmp_path / "media"))
    app, _, _ = entorno
    c = app.test_client()
    c.post("/login", data={"pin": "7777"})
    assert c.get("/api/app-android").get_json()["disponible"] is False
    assert c.get("/descargar/app-android").status_code == 404


def test_version_del_apk_y_descarga_sin_sesion(entorno, tmp_path, monkeypatch):
    from src.pwa import app as base
    media = tmp_path / "media"
    (media / "apk").mkdir(parents=True)
    (media / "apk" / "bitacora-campo.apk").write_bytes(b"PK fake")
    (media / "apk" / "bitacora-campo.json").write_text('{"version_code": 7, "version": "1.7"}', encoding="utf-8")
    monkeypatch.setattr(base, "MEDIA_DIR_DEFAULT", str(media))
    app, _, _ = entorno
    c = app.test_client()
    c.post("/login", data={"pin": "7777"})
    info = c.get("/api/app-android").get_json()
    assert info["disponible"] is True and info["version_code"] == 7 and info["version"] == "1.7"
    # Chrome baja el archivo sin la sesión de la app.
    r = app.test_client().get("/descargar/app-android")
    assert r.status_code == 200 and r.data == b"PK fake"


def test_entrar_con_huella_usa_el_codigo_del_celular(entorno):
    app, _, u_path = entorno
    token = _token(app)
    c = app.test_client()
    assert c.get("/api/usuario").get_json().get("autenticado") is not True
    r = c.post("/api/dispositivo/login", headers={"Authorization": "Bearer " + token})
    assert r.status_code == 200 and r.get_json()["nombre"] == "Andres"
    u = c.get("/api/usuario").get_json()
    assert u["user_id"] == 300 and u["rol"] == "TRABAJADOR"
    # Código inventado o usuario borrado: no entra.
    assert app.test_client().post("/api/dispositivo/login", headers={"Authorization": "Bearer x"}).status_code == 401
    with open(u_path, "w", encoding="utf-8") as f:
        json.dump([], f)
    assert app.test_client().post("/api/dispositivo/login",
                                  headers={"Authorization": "Bearer " + token}).status_code == 401
