"""Contar con foto (Jaime, 2027-01-01/02): el celular reconoce las vacas en
una foto del potrero, la persona corrige los puntos con el dedo y el total se
compara con los animales ACTIVOS del potrero. Se guarda como un conteo más de
"Contar por potrero", con modo 'foto' (cuántos, no cuáles)."""
import os
import sqlite3
from pathlib import Path

from src.db.database import Database
from tests.test_operario_potreros import _cliente, _setup

RAIZ = Path(__file__).resolve().parents[1]


def _conteo_foto(**extra):
    payload = {"modo": "foto", "potrero_id": 1, "potrero_nombre": "La Loma", "hora": "07:40",
               "esperados": 45, "contados": 43, "detectados_ia": 40}
    payload.update(extra)
    return payload


def test_conteo_con_foto_queda_registrado(tmp_path):
    app, _ = _setup(tmp_path)
    c = _cliente(app, "3333")  # el operario también cuenta con foto
    r = c.post("/api/sync", json={"eventos": [
        {"tipo": "conteo_potrero", "id_local": "f1", "fecha": "2027-01-02", "payload": _conteo_foto()},
    ]}).get_json()
    assert r["ids_ok"] == ["f1"] and not r["errores"]
    conteos = _cliente(app, "1234").get("/api/potreros/conteos?potrero_id=1").get_json()["conteos"]
    assert len(conteos) == 1
    k = conteos[0]
    assert k["modo"] == "foto"
    assert (k["total"], k["vistos"], k["detectados_ia"]) == (45, 43, 40)
    assert k["faltantes"] == [] and k["por"] == "Pedro"


def test_conteo_con_foto_sin_animales_no_se_guarda(tmp_path):
    app, _ = _setup(tmp_path)
    r = _cliente(app, "1234").post("/api/sync", json={"eventos": [
        {"tipo": "conteo_potrero", "id_local": "f0", "payload": _conteo_foto(contados=0)},
        {"tipo": "conteo_potrero", "id_local": "f2", "payload": _conteo_foto(esperados="muchos")},
    ]}).get_json()
    assert len(r["errores"]) == 2
    assert set(r["ids_ok"]) == {"f0", "f2"}  # salen de la cola: reintentar no los arregla
    assert _cliente(app, "1234").get("/api/potreros/conteos").get_json()["conteos"] == []


def test_conteo_por_lista_sigue_igual(tmp_path):
    app, _ = _setup(tmp_path)
    _cliente(app, "1234").post("/api/sync", json={"eventos": [
        {"tipo": "conteo_potrero", "id_local": "l1", "payload": {"potrero_id": 1, "vistos": ["47"], "faltantes": ["50"]}},
    ]})
    k = _cliente(app, "1234").get("/api/potreros/conteos").get_json()["conteos"][0]
    assert k["modo"] == "lista" and (k["total"], k["vistos"]) == (2, 1) and k["faltantes"] == ["50"]


def test_base_vieja_recibe_columnas_de_conteo_con_foto(tmp_path):
    ruta = str(tmp_path / "vieja.db")
    con = sqlite3.connect(ruta)
    con.execute("CREATE TABLE conteos_potrero (id INTEGER PRIMARY KEY, fecha TEXT NOT NULL, hora TEXT, "
                "potrero_id INTEGER, potrero_nombre TEXT, total INTEGER NOT NULL, vistos INTEGER NOT NULL, "
                "faltantes TEXT, vistos_tags TEXT, notas TEXT, registrado_por INTEGER, "
                "registrado_por_nombre TEXT, creado_en TEXT)")
    con.execute("INSERT INTO conteos_potrero (fecha, total, vistos) VALUES ('2026-10-10', 3, 3)")
    con.commit()
    con.close()
    db = Database(ruta).create_tables()
    try:
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(conteos_potrero)").fetchall()}
        assert {"modo", "detectados_ia"} <= cols
        assert db.query_one("SELECT modo FROM conteos_potrero")["modo"] == "lista"
    finally:
        db.close()


def test_pantalla_y_contador_en_la_app():
    js = (RAIZ / "src/pwa/static/app.js").read_text(encoding="utf-8")
    assert "Contar con foto" in js
    assert '"/static/vision/v1/' in js  # archivos locales, nunca de internet
    assert 'modo: "foto"' in js
    sw = (RAIZ / "src/pwa/static/sw.js").read_text(encoding="utf-8")
    assert "CACHE_VISION" in sw and "/static/vision/" in sw
    # La caché del contador no se borra al actualizar la app.
    assert "k !== CACHE_VISION" in sw


def test_contador_se_baja_al_armar_la_imagen():
    docker = (RAIZ / "Dockerfile").read_text(encoding="utf-8")
    assert "scripts/descargar_vision.py" in docker
    assert "src/pwa/static/vision/" in (RAIZ / ".gitignore").read_text(encoding="utf-8")
    script = (RAIZ / "scripts/descargar_vision.py").read_text(encoding="utf-8")
    assert "tasks-vision-1.5.0.tgz" in script and "_SHA256 = " in script
    assert 'VERSION = "v1"' in script


def test_caddy_permite_webassembly_y_se_reinicia_al_cambiar():
    caddy = (RAIZ / "deploy/Caddyfile").read_text(encoding="utf-8")
    assert "script-src 'self' 'wasm-unsafe-eval';" in caddy
    flujo = (RAIZ / ".github/workflows/docker.yml").read_text(encoding="utf-8")
    assert "docker compose restart caddy" in flujo
    assert os.path.isfile(RAIZ / "scripts/descargar_vision.py")
