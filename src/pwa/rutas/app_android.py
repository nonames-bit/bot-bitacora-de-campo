"""App Android de la finca: ubicación en segundo plano.

La bitácora en el navegador no puede usar el GPS con el celular bloqueado.
La app Android (carpeta ``android/``) abre la misma bitácora en una
ventana y, aparte, un servicio que manda la ubicación aunque el celular esté
en el bolsillo.

Flujo:
1. El operario entra a la bitácora dentro de la app con su PIN de siempre.
2. La página detecta la app (``window.BitacoraAndroid``) y pide un código
   propio para ese celular (``POST /api/dispositivo/token``, con sesión).
3. El servicio de la app manda los puntos con ese código
   (``POST /api/telemetria/lote``, sin sesión: la sesión del navegador se
   pierde cuando Android cierra la app). Los puntos sin señal se guardan en
   el celular y se mandan después con su fecha y hora reales.

Se guarda solo el hash del código. Si el usuario se borra de users.json, el
código deja de servir.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
from datetime import datetime

from flask import jsonify, request, send_file, session

from .. import app as _base
from ..app import _db, _rol_de

logger = logging.getLogger("src.pwa.app")

MAX_PUNTOS_LOTE = 500
NOMBRE_APK = "bitacora-campo.apk"

_SQL_TABLA = """
CREATE TABLE IF NOT EXISTS dispositivos_gps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL,
    usuario_nombre TEXT,
    rol TEXT,
    equipo TEXT,
    creado_en TEXT,
    ultimo_uso TEXT,
    activo INTEGER NOT NULL DEFAULT 1
)
"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _ahora() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ruta_apk() -> str:
    media = _base.MEDIA_DIR_DEFAULT
    if not os.path.isabs(media):
        media = os.path.join(_base.RAIZ_PROYECTO, media)
    return os.path.join(media, "apk", NOMBRE_APK)


def registrar(app, ctx, h):
    db_path = ctx.db_path
    users_file = ctx.users_file

    def _tabla(db) -> None:
        db.conn.execute(_SQL_TABLA)

    @app.post("/api/dispositivo/token")
    def dispositivo_token():
        """Da un código nuevo para el celular donde está abierta la app."""
        uid = session.get("user_id")
        if not session.get("autenticado") or uid is None:
            return jsonify({"ok": False, "error": "Entre con su PIN primero."}), 401
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Este usuario no puede usar la app de rastreo."}), 400
        datos = request.get_json(silent=True) or {}
        equipo = str(datos.get("equipo") or "")[:80]
        token = secrets.token_urlsafe(32)
        db = _db(db_path)
        try:
            _tabla(db)
            db.conn.execute(
                "INSERT INTO dispositivos_gps (token_hash, user_id, usuario_nombre, rol, equipo, creado_en) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (_hash(token), uid_int, session.get("nombre") or "", h._rol_actual() or "", equipo, _ahora()),
            )
            db.conn.commit()
        finally:
            db.close()
        return jsonify({"ok": True, "token": token, "nombre": session.get("nombre") or ""})

    @app.post("/api/telemetria/lote")
    def telemetria_lote_dispositivo():
        """Puntos GPS que manda la app Android (con el código del celular)."""
        auth = request.headers.get("Authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token:
            return jsonify({"ok": False, "error": "Falta el código del celular."}), 401
        db = _db(db_path)
        try:
            _tabla(db)
            fila = db.query_one(
                "SELECT id, user_id, usuario_nombre, rol FROM dispositivos_gps WHERE token_hash = ? AND activo = 1",
                (_hash(token),),
            )
            if not fila:
                return jsonify({"ok": False, "error": "Código no válido. Vuelva a entrar con su PIN."}), 401
            rol = _rol_de(fila["user_id"], users_file)
            if not rol:
                return jsonify({"ok": False, "error": "Usuario revocado."}), 401
            datos = request.get_json(silent=True) or {}
            puntos = datos.get("puntos") or []
            if not isinstance(puntos, list):
                return jsonify({"ok": False, "error": "Formato inválido."}), 400
            guardados = 0
            for p in puntos[:MAX_PUNTOS_LOTE]:
                if not isinstance(p, dict):
                    continue
                try:
                    lat, lon = float(p.get("lat")), float(p.get("lon"))
                except (TypeError, ValueError):
                    continue
                acc = p.get("precision_m")
                try:
                    acc = float(acc) if acc is not None else None
                except (TypeError, ValueError):
                    acc = None
                if db.registrar_telemetria_gps(
                    user_id=fila["user_id"],
                    usuario_nombre=fila["usuario_nombre"],
                    rol=rol,
                    lat=lat,
                    lon=lon,
                    precision_m=acc,
                    evento_origen="segundo_plano",
                    fecha=str(p.get("fecha") or "")[:10] or None,
                    hora=str(p.get("hora") or "")[:8] or None,
                ):
                    guardados += 1
            db.conn.execute("UPDATE dispositivos_gps SET ultimo_uso = ? WHERE id = ?", (_ahora(), fila["id"]))
            db.conn.commit()
            # Recibidos (aunque estén fuera de la finca y no se guarden): la
            # app los borra de su cola.
            return jsonify({"ok": True, "recibidos": min(len(puntos), MAX_PUNTOS_LOTE), "guardados": guardados})
        finally:
            db.close()

    @app.post("/api/dispositivo/login")
    def dispositivo_login():
        """Entrar con huella dentro de la app Android.

        La app pide la huella (o el bloqueo del celular) y, si la persona la
        pasa, manda el código de ese celular. El código solo existe si esa
        persona ya entró antes con su PIN en ese celular; se borra al cerrar
        sesión.
        """
        auth = request.headers.get("Authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token:
            return jsonify({"ok": False, "error": "Falta el código del celular."}), 401
        db = _db(db_path)
        try:
            _tabla(db)
            fila = db.query_one(
                "SELECT id, user_id FROM dispositivos_gps WHERE token_hash = ? AND activo = 1",
                (_hash(token),),
            )
        finally:
            db.close()
        if not fila:
            return jsonify({"ok": False, "error": "Entre con su PIN una vez en este celular."}), 401
        try:
            try:
                from ...server.auth import Auth
            except (ImportError, ValueError):
                from src.server.auth import Auth  # type: ignore
            usuario = next((u for u in Auth(users_file).usuarios
                            if str(u.get("user_id")) == str(fila["user_id"])), None)
        except Exception:
            usuario = None
        if not usuario or not _rol_de(fila["user_id"], users_file):
            return jsonify({"ok": False, "error": "Usuario revocado."}), 401
        session.clear()
        session["autenticado"] = True
        session["user_id"] = usuario.get("user_id")
        session["telegram_id"] = usuario.get("telegram_id")
        session["nombre"] = usuario.get("nombre") or "Usuario"
        session["rol"] = usuario.get("rol") or "TRABAJADOR"
        session["avatar"] = usuario.get("avatar") or "vaquero"
        return jsonify({"ok": True, "nombre": session["nombre"]})

    @app.get("/descargar/app-android")
    def descargar_app_android():
        ruta = ruta_apk()
        if not os.path.exists(ruta):
            return ("La app Android todavía no está publicada en el servidor.", 404)
        return send_file(ruta, mimetype="application/vnd.android.package-archive",
                         as_attachment=True, download_name=NOMBRE_APK)

    @app.get("/api/app-android")
    def info_app_android():
        ruta = ruta_apk()
        if not os.path.exists(ruta):
            return jsonify({"ok": True, "disponible": False})
        fecha = datetime.fromtimestamp(os.path.getmtime(ruta)).strftime("%Y-%m-%d %H:%M")
        # Número de versión que deja el workflow android junto al APK.
        version_code = None
        version = None
        try:
            with open(ruta[:-4] + ".json", encoding="utf-8") as f:
                meta = json.load(f)
            version_code = int(meta.get("version_code"))
            version = str(meta.get("version") or "")
        except (OSError, ValueError, TypeError):
            pass
        return jsonify({"ok": True, "disponible": True, "fecha": fecha,
                        "tamano_mb": round(os.path.getsize(ruta) / 1048576, 1),
                        "version_code": version_code, "version": version})
