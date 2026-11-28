"""Buscar el animal por su foto en el potrero (Jaime, 2026-11-28): las
chapetas sucias no se leen, pero él reconoce los animales por la foto. La
lista de potreros trae la miniatura de cada animal y /media/mini/ la sirve
pequeña para que quepa en el celular y sirva sin señal."""
import io
import json
from pathlib import Path

from PIL import Image

from src.db.database import Database
from src.engine.dashboard_data import listado_potreros
from src.pwa import app as pwa_app
from src.pwa.app import crear_app


def _foto(path: Path, size=(1600, 1200)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (120, 90, 60)).save(path, "JPEG")


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(pwa_app, "RAIZ_PROYECTO", str(tmp_path))
    monkeypatch.setattr(pwa_app, "MEDIA_DIR_DEFAULT", "media")
    db_path = str(tmp_path / "bitacora.db")
    db = Database(db_path).create_tables()
    db.registrar_potrero(nombre="La Loma", codigo="P1")
    db.registrar_animal("47", nombre="Carranga", sexo="Hembra", fecha_nacimiento="2019-01-01",
                        potrero="La Loma", estado="ACTIVO")
    db.registrar_animal("50", sexo="Hembra", fecha_nacimiento="2025-06-01", potrero="La Loma", estado="ACTIVO")
    db.registrar_animal("51", sexo="Macho", fecha_nacimiento="2024-06-01", potrero="La Loma", estado="ACTIVO")
    db.registrar_animal("99", sexo="Hembra", fecha_nacimiento="2018-01-01", potrero="La Loma", estado="VENDIDO")
    _foto(tmp_path / "media" / "perfil_47_1.jpg")
    _foto(tmp_path / "media" / "perfil_47_2.jpg")
    _foto(tmp_path / "media" / "factura_51_1.jpg")
    _foto(tmp_path / "media" / "huerfana_50.jpg")
    db.registrar_foto("media/perfil_47_1.jpg", animal_tag="47", caption="Foto de perfil")
    db.registrar_foto("media/perfil_47_2.jpg", animal_tag="47", caption="Foto de perfil")
    db.registrar_foto("media/factura_51_1.jpg", animal_tag="51", caption="Factura sal")
    db.insert("fotos", dict(animal_id=None, tag="50", fecha="2026-11-01", ruta="media/huerfana_50.jpg"))
    db.registrar_foto("media/perfil_99.jpg", animal_tag="99")
    db.close()
    users = [
        {"user_id": 1, "nombre": "Duenio", "rol": "OWNER", "pin": "1234"},
        {"user_id": 4, "nombre": "Pedro", "rol": "TRABAJADOR", "pin": "3333"},
    ]
    u_path = str(tmp_path / "users.json")
    with open(u_path, "w", encoding="utf-8") as f:
        json.dump(users, f)
    app = crear_app(db_path, users_file=u_path, password="master-password")
    app.config.update({"TESTING": True})
    return app, db_path


def _cliente(app, pin):
    c = app.test_client()
    c.post("/login", data={"pin": pin})
    return c


def test_listado_trae_la_foto_mas_reciente_de_cada_animal(tmp_path, monkeypatch):
    _, db_path = _setup(tmp_path, monkeypatch)
    db = Database(db_path)
    try:
        res = listado_potreros(db)
    finally:
        db.close()
    animales = {a["tag"]: a for a in res["potreros"][0]["animales"]}
    assert "99" not in animales  # vendido: no está en el potrero
    assert animales["47"]["foto"] == "/media/mini/perfil_47_2.jpg"
    assert animales["50"]["foto"] == "/media/mini/huerfana_50.jpg"  # huérfana con su arete
    assert animales["51"]["foto"] is None  # una factura no es foto del animal


def test_miniatura_pequena_y_guardada(tmp_path, monkeypatch):
    app, _ = _setup(tmp_path, monkeypatch)
    c = _cliente(app, "3333")
    r = c.get("/media/mini/perfil_47_2.jpg")
    assert r.status_code == 200
    im = Image.open(io.BytesIO(r.data))
    assert max(im.size) == 320
    assert (tmp_path / "media" / ".mini" / "perfil_47_2.jpg").is_file()
    assert c.get("/media/mini/perfil_47_2.jpg").status_code == 200  # segunda vez, desde disco


def test_miniatura_no_existe_ni_sale_de_media(tmp_path, monkeypatch):
    app, _ = _setup(tmp_path, monkeypatch)
    c = _cliente(app, "3333")
    assert c.get("/media/mini/no_hay.jpg").status_code == 404
    assert c.get("/media/mini/../bitacora.db").status_code == 404


def test_miniatura_de_factura_solo_para_gestion(tmp_path, monkeypatch):
    app, _ = _setup(tmp_path, monkeypatch)
    assert _cliente(app, "3333").get("/media/mini/factura_51_1.jpg").status_code == 403
    assert _cliente(app, "1234").get("/media/mini/factura_51_1.jpg").status_code == 200


def test_app_js_buscar_por_foto():
    raiz = Path(__file__).resolve().parent.parent / "src" / "pwa" / "static"
    js = (raiz / "app.js").read_text(encoding="utf-8")
    assert "function bindBuscarPorFoto" in js
    assert 'bindBuscarPorFoto("cap-tag")' in js
    assert 'bindBuscarPorFoto("san-tag"' in js
    assert 'bindBuscarPorFoto("input-tag-ficha-vista"' in js
    assert 'bindBuscarPorFoto("input-tag-buscar-rapido"' in js
    sw = (raiz / "sw.js").read_text(encoding="utf-8")
    assert "CACHE_FOTOS" in sw and "/media/mini/" in sw
