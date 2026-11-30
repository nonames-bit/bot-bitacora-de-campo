"""Galería de fotos por lado (Jaime, 2026-11-30): cada animal puede tener
foto del lado izquierdo, derecho, cara y atrás/ubre, y una principal (la de la
ficha, Buscar por foto y Contar por potrero). La de lado izquierdo o una sin
lado pasa a ser la principal, como la foto de perfil de siempre; las otras no
le quitan el puesto."""
import base64
import io
import json
from pathlib import Path

from PIL import Image

from src.db.database import Database
from src.engine.dashboard_data import listado_potreros
from src.pwa import app as pwa_app
from src.pwa.app import crear_app, datos_ficha


def _b64():
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (120, 90, 60)).save(buf, "JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(pwa_app, "RAIZ_PROYECTO", str(tmp_path))
    monkeypatch.setattr(pwa_app, "MEDIA_DIR_DEFAULT", "media")
    db_path = str(tmp_path / "bitacora.db")
    db = Database(db_path).create_tables()
    db.registrar_potrero(nombre="La Loma", codigo="P1")
    db.registrar_animal("47", nombre="Carranga", sexo="Hembra", fecha_nacimiento="2019-01-01",
                        potrero="La Loma", estado="ACTIVO")
    db.close()
    u_path = tmp_path / "users.json"
    u_path.write_text(json.dumps([{"user_id": 1, "nombre": "Duenio", "rol": "OWNER", "pin": "1234"}]), encoding="utf-8")
    app = crear_app(db_path, users_file=str(u_path), password="master-password")
    app.config.update({"TESTING": True})
    c = app.test_client()
    c.post("/login", data={"pin": "1234"})
    return c, db_path


def _subir(c, vista=None):
    body = {"foto_base64": _b64()}
    if vista:
        body["vista"] = vista
    r = c.post("/api/animal/47/foto", json=body)
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _ficha(db_path):
    return datos_ficha("47", db_path=db_path)


def test_columnas_nuevas_en_base_vieja(tmp_path):
    # Base creada sin las columnas: create_tables las agrega.
    import sqlite3
    p = tmp_path / "vieja.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE fotos (id INTEGER PRIMARY KEY AUTOINCREMENT, animal_id INTEGER, tag TEXT, "
                "fecha TEXT, ruta TEXT NOT NULL, caption TEXT, user_id INTEGER, notas TEXT)")
    con.commit()
    con.close()
    db = Database(str(p)).create_tables()
    cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(fotos)").fetchall()}
    db.close()
    assert {"vista", "principal", "ocr_text"} <= cols


def test_otro_lado_no_quita_la_principal(tmp_path, monkeypatch):
    c, db_path = _setup(tmp_path, monkeypatch)
    perfil = _subir(c)                 # foto de perfil (sin lado): principal
    cara = _subir(c, "CARA")           # más nueva, pero no es la principal
    f = _ficha(db_path)
    assert f["fotos"][0]["id"] == perfil["foto_id"] and f["fotos"][0]["principal"]
    assert {x["id"]: x["vista"] for x in f["fotos"]}[cara["foto_id"]] == "CARA"
    izq = _subir(c, "IZQ")             # el lado izquierdo sí pasa a ser la principal
    f = _ficha(db_path)
    assert f["fotos"][0]["id"] == izq["foto_id"]
    assert sum(1 for x in f["fotos"] if x["principal"]) == 1


def test_lado_derecho_con_foto_vieja_sin_marcar(tmp_path, monkeypatch):
    c, db_path = _setup(tmp_path, monkeypatch)
    db = Database(db_path)
    (Path(tmp_path) / "media").mkdir(exist_ok=True)
    vieja = db.registrar_foto("media/vieja_47.jpg", animal_tag="47")  # antes de la galería
    db.close()
    _subir(c, "DER")
    assert _ficha(db_path)["fotos"][0]["id"] == vieja


def test_poner_como_principal(tmp_path, monkeypatch):
    c, db_path = _setup(tmp_path, monkeypatch)
    _subir(c)
    cara = _subir(c, "CARA")
    r = c.post(f"/api/animal/47/foto/{cara['foto_id']}/principal")
    assert r.status_code == 200
    assert _ficha(db_path)["fotos"][0]["id"] == cara["foto_id"]
    db = Database(db_path)
    try:
        assert listado_potreros(db)["potreros"][0]["animales"][0]["foto"].endswith(cara["url"].split("/")[-1])
    finally:
        db.close()
    # Una foto de otro animal no se puede poner.
    assert c.post("/api/animal/47/foto/99999/principal").status_code == 404


def test_lado_invalido(tmp_path, monkeypatch):
    c, _ = _setup(tmp_path, monkeypatch)
    r = c.post("/api/animal/47/foto", json={"foto_base64": _b64(), "vista": "ARRIBA"})
    assert r.status_code == 400


def test_listado_trae_los_lados_en_orden(tmp_path, monkeypatch):
    c, db_path = _setup(tmp_path, monkeypatch)
    _subir(c, "CARA")
    _subir(c, "IZQ")
    der1 = _subir(c, "DER")
    der2 = _subir(c, "DER")  # la más nueva de cada lado
    db = Database(db_path)
    try:
        a = listado_potreros(db)["potreros"][0]["animales"][0]
    finally:
        db.close()
    assert [v["vista"] for v in a["vistas"]] == ["IZQ", "DER", "CARA"]
    der = a["vistas"][1]["foto"]
    assert der.startswith("/media/mini/") and der.endswith(der2["url"].split("/")[-1])
    assert not der.endswith(der1["url"].split("/")[-1])


def test_app_js_galeria_y_graficas():
    js = (Path(__file__).resolve().parents[1] / "src" / "pwa" / "static" / "app.js").read_text(encoding="utf-8")
    assert "Ver fotos del animal" in js
    assert "Ver gráficas mes a mes" in js
    assert "/api/indicadores/mensual" in js
    assert "Ver otros lados" in js
