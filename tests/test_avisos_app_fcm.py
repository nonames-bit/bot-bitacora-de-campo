"""Avisos nativos de la app Android por Firebase (src/server/fcm_sender.py).

Nunca se llama a Google: el envío y la prueba de la clave se reemplazan."""
import io
import json

import pytest

from src.db.database import Database
from src.pwa.app import crear_app
from src.server import fcm_sender, push_sender

GOOGLE_SERVICES = {
    "project_info": {"project_number": "123456789", "project_id": "finca-ja"},
    "client": [
        {"client_info": {"mobilesdk_app_id": "1:123:android:otra",
                         "android_client_info": {"package_name": "com.otra.app"}},
         "api_key": [{"current_key": "AIza-otra"}]},
        {"client_info": {"mobilesdk_app_id": "1:123:android:abc",
                         "android_client_info": {"package_name": "co.ganaderiaja.bitacora"}},
         "api_key": [{"current_key": "AIza-buena"}]},
    ],
}
CUENTA = {"type": "service_account", "project_id": "finca-ja", "private_key_id": "k1",
          "private_key": "-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----\n",
          "client_email": "firebase-adminsdk@finca-ja.iam.gserviceaccount.com"}


@pytest.fixture(autouse=True)
def _ajustes_en_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("FIREBASE_CONFIG_FILE", str(tmp_path / "firebase_avisos.json"))
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("VAPID_CLAIMS_EMAIL", raising=False)


def test_reconoce_google_services_y_toma_la_app_de_la_finca():
    tipo, datos = fcm_sender.leer_archivo(json.dumps(GOOGLE_SERVICES))
    assert tipo == "cliente"
    assert datos == {"app_id": "1:123:android:abc", "api_key": "AIza-buena",
                     "project_id": "finca-ja", "sender_id": "123456789"}


def test_google_services_de_otra_app_explica_el_nombre():
    otro = dict(GOOGLE_SERVICES, client=[GOOGLE_SERVICES["client"][0]])
    with pytest.raises(fcm_sender.ArchivoInvalido, match="co.ganaderiaja.bitacora"):
        fcm_sender.leer_archivo(json.dumps(otro))


def test_reconoce_cuenta_de_servicio_y_rechaza_otros():
    assert fcm_sender.leer_archivo(json.dumps(CUENTA))[0] == "cuenta"
    with pytest.raises(fcm_sender.ArchivoInvalido):
        fcm_sender.leer_archivo("no es json")
    with pytest.raises(fcm_sender.ArchivoInvalido):
        fcm_sender.leer_archivo(json.dumps({"hola": 1}))


def test_configurado_solo_con_los_dos_archivos():
    assert not fcm_sender.configurado()
    fcm_sender.guardar_parte("cliente", fcm_sender.leer_archivo(json.dumps(GOOGLE_SERVICES))[1])
    assert not fcm_sender.configurado()
    fcm_sender.guardar_parte("cuenta", CUENTA)
    assert fcm_sender.configurado()
    est = fcm_sender.estado()
    assert est["proyecto"] == "finca-ja" and not est["proyectos_distintos"]
    assert "private_key" not in json.dumps(est)


def test_enviar_push_manda_por_firebase_a_la_app_y_limpia_vencidos(db, monkeypatch):
    monkeypatch.setattr(fcm_sender, "configurado", lambda: True)
    enviados = []

    def falso(token, titulo, cuerpo, url="/", tag="", urgente=False):
        enviados.append((token, titulo, url, urgente))
        return "vencido" if token == "viejo" else "ok"

    monkeypatch.setattr(fcm_sender, "enviar", falso)
    db.guardar_push_suscripcion("fcm:bueno", user_id="7")
    db.guardar_push_suscripcion("fcm:viejo", user_id="7")
    db.guardar_push_suscripcion("fcm:de-otro", user_id="8")
    # Sin VAPID: la suscripción del navegador se salta sin fallar.
    db.guardar_push_suscripcion("https://fcm.googleapis.com/x", user_id="7", p256dh="p", auth="a")

    r = push_sender.enviar_push(db, "Tarea", "Revisar cerca", url="/?tareas=1", user_ids=[7], urgente=True)

    assert r == {"enviados": 1, "fallidos": 0, "vencidas_limpiadas": 1}
    assert sorted(t for t, *_ in enviados) == ["bueno", "viejo"]
    assert ("bueno", "Tarea", "/?tareas=1&at=Tarea&ac=Revisar+cerca", True) in enviados
    restantes = {s["endpoint"] for s in db.listar_push_suscripciones()}
    assert "fcm:viejo" not in restantes and "fcm:bueno" in restantes


def test_sin_firebase_no_toca_los_celulares_de_la_app(db, monkeypatch):
    llamadas = []
    monkeypatch.setattr(fcm_sender, "enviar", lambda *a, **k: llamadas.append(a) or "ok")
    db.guardar_push_suscripcion("fcm:bueno", user_id="7")
    assert push_sender.enviar_push(db, "T", "C")["enviados"] == 0
    assert llamadas == []


# ----------------------------------------------------------------- rutas
@pytest.fixture
def entorno(tmp_path):
    ruta = str(tmp_path / "bitacora.db")
    Database(ruta).create_tables().close()
    users = [{"user_id": 1, "nombre": "Jaime", "rol": "OWNER", "pin": "1111"},
             {"user_id": 300, "nombre": "Andres", "rol": "TRABAJADOR", "pin": "7777"}]
    u_path = str(tmp_path / "users.json")
    with open(u_path, "w", encoding="utf-8") as f:
        json.dump(users, f)
    app = crear_app(ruta, users_file=u_path, password="master-password")
    app.config.update({"TESTING": True})
    return app, ruta


def _token(app, pin="7777"):
    c = app.test_client()
    c.post("/login", data={"pin": pin})
    return c.post("/api/dispositivo/token", json={}).get_json()["token"]


def _subir(c, datos):
    return c.post("/api/avisos-app/archivo", content_type="multipart/form-data",
                  data={"archivo": (io.BytesIO(json.dumps(datos).encode()), "x.json")})


def test_dueno_sube_los_dos_archivos_y_la_app_se_registra(entorno, monkeypatch):
    app, ruta = entorno
    monkeypatch.setattr(fcm_sender, "probar_cuenta", lambda cuenta: None)
    token = _token(app)
    otro = app.test_client()  # la app, sin sesión
    bearer = {"Authorization": "Bearer " + token}
    assert otro.get("/api/app/firebase", headers=bearer).get_json() == {"ok": True, "configurado": False}

    dueno = app.test_client()
    dueno.post("/login", data={"pin": "1111"})
    r = _subir(dueno, GOOGLE_SERVICES)
    assert r.status_code == 200 and r.get_json()["subido"] == "cliente" and not r.get_json()["configurado"]
    r = _subir(dueno, CUENTA)
    assert r.get_json()["configurado"] is True

    cfg = otro.get("/api/app/firebase", headers=bearer).get_json()
    assert cfg["configurado"] and cfg["app_id"] == "1:123:android:abc" and "private_key" not in cfg

    assert otro.post("/api/app/aviso-token", headers=bearer, json={"codigo": "c1"}).status_code == 200
    assert otro.post("/api/app/aviso-token", headers=bearer, json={"codigo": "c2", "anterior": "c1"}).status_code == 200
    d = Database(ruta)
    filas = [(s["endpoint"], s["user_id"]) for s in d.listar_push_suscripciones()]
    d.close()
    assert filas == [("fcm:c2", "300")]
    assert dueno.get("/api/avisos-app").get_json()["celulares"] == 1

    otro.post("/api/app/aviso-token/borrar", headers=bearer, json={"codigo": "c2"})
    d = Database(ruta)
    assert d.listar_push_suscripciones() == []
    d.close()


def test_rutas_de_la_app_piden_codigo_y_las_de_sistema_dueno(entorno):
    app, _ = entorno
    c = app.test_client()
    assert c.get("/api/app/firebase").status_code == 401
    assert c.post("/api/app/aviso-token", headers={"Authorization": "Bearer malo"},
                  json={"codigo": "x"}).status_code == 401
    trabajador = app.test_client()
    trabajador.post("/login", data={"pin": "7777"})
    assert trabajador.get("/api/avisos-app").status_code == 403
    assert _subir(trabajador, CUENTA).status_code == 403


def test_archivo_equivocado_o_clave_rechazada(entorno, monkeypatch):
    app, _ = entorno
    dueno = app.test_client()
    dueno.post("/login", data={"pin": "1111"})
    r = _subir(dueno, {"cualquier": "cosa"})
    assert r.status_code == 400 and "No reconozco" in r.get_json()["error"]
    monkeypatch.setattr(fcm_sender, "probar_cuenta", lambda cuenta: "Google no aceptó esta clave.")
    r = _subir(dueno, CUENTA)
    assert r.status_code == 422
    assert not fcm_sender.estado()["cuenta"]


def test_estado_push_dice_si_la_app_esta_registrada(entorno, monkeypatch):
    app, ruta = entorno
    monkeypatch.setattr(fcm_sender, "configurado", lambda: True)
    d = Database(ruta)
    d.guardar_push_suscripcion("fcm:abc", user_id="300")
    d.close()
    c = app.test_client()
    c.post("/login", data={"pin": "7777"})
    est = c.get("/api/push/estado").get_json()
    assert est["app_listo"] is True and est["app_celulares"] == 1
    enviados = []
    monkeypatch.setattr(fcm_sender, "enviar", lambda t, *a, **k: enviados.append(t) or "ok")
    r = c.post("/api/push/probar", json={"espera": 0}).get_json()
    assert r["ok"] and enviados == ["abc"]


def test_url_del_aviso_lleva_titulo_y_texto_para_leerlo_al_tocar():
    from urllib.parse import parse_qs, urlsplit
    u = push_sender.url_con_aviso("/?v=revision", "Registro por revisar", "Andrés: parto de la 105 & cría")
    p = urlsplit(u)
    q = parse_qs(p.query)
    assert p.path == "/" and q["v"] == ["revision"]
    assert q["at"] == ["Registro por revisar"] and q["ac"] == ["Andrés: parto de la 105 & cría"]
    # No se duplica si ya venía, y nunca se vuelve una dirección de afuera.
    assert parse_qs(urlsplit(push_sender.url_con_aviso(u, "Otro", "x")).query)["at"] == ["Otro"]
    assert push_sender.url_con_aviso("https://otro.sitio/x", "T", "C") == "https://otro.sitio/x"


def test_firebase_recibe_la_url_con_el_texto(db, monkeypatch):
    monkeypatch.setattr(fcm_sender, "configurado", lambda: True)
    urls = []
    monkeypatch.setattr(fcm_sender, "enviar", lambda t, titulo, cuerpo, url="/", **k: urls.append(url) or "ok")
    db.guardar_push_suscripcion("fcm:a", user_id="7")
    push_sender.enviar_push(db, "🐄 Tareas de hoy", "3 por palpar", url="/", user_ids=[7])
    assert urls and "at=" in urls[0] and "ac=3+por+palpar" in urls[0]
