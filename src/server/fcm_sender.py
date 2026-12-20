"""Avisos nativos para la app Android por Firebase Cloud Messaging (FCM).

La app Android abre la bitácora en una ventana (WebView), y esa ventana no
admite las notificaciones web (Web Push) que usa ``push_sender``: dentro de
la app no llegaba ningún aviso. Con FCM el servidor le manda el aviso a
Google y Android lo entrega aunque la app esté cerrada o el celular dormido.

Configuración (sin tocar el servidor): el propietario sube dos archivos en
Sistema → Avisos:

* ``google-services.json``: datos públicos del proyecto Firebase que la app
  necesita para registrarse (se los entrega ``/api/app/firebase``).
* La clave de la "cuenta de servicio" (JSON con ``private_key``): con ella
  el servidor firma los envíos. Nunca sale del servidor.

Se guardan en ``data/firebase_avisos.json`` (permisos 600). Cada celular
registra su código de FCM en ``push_suscripciones`` con el endpoint
``fcm:<código>``, así los mismos filtros por usuario de ``enviar_push``
sirven para la app y para el navegador.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger("bitacora.fcm_sender")

PAQUETE_APP = "co.ganaderiaja.bitacora"
PREFIJO = "fcm:"
TTL_SEGUNDOS = 24 * 3600  # igual que Web Push: cubre una noche sin señal
_ALCANCE = "https://www.googleapis.com/auth/firebase.messaging"

_bloqueo = threading.Lock()
_credenciales_cache: dict[str, Any] = {}


# ----------------------------------------------------------------- ajustes
def _carpeta_datos() -> str:
    db = os.getenv("BITACORA_DB", "").strip() or os.path.join("data", "bitacora.db")
    return os.path.dirname(os.path.abspath(db))


def ruta_ajustes() -> str:
    return os.getenv("FIREBASE_CONFIG_FILE", "").strip() or os.path.join(_carpeta_datos(), "firebase_avisos.json")


def leer_ajustes() -> dict:
    try:
        with open(ruta_ajustes(), encoding="utf-8") as f:
            datos = json.load(f)
        return datos if isinstance(datos, dict) else {}
    except (OSError, ValueError):
        return {}


def _escribir_ajustes(datos: dict) -> None:
    ruta = ruta_ajustes()
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    tmp = f"{ruta}.{uuid.uuid4().hex[:6]}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ruta)
    _credenciales_cache.clear()


def borrar_ajustes() -> None:
    try:
        os.remove(ruta_ajustes())
    except FileNotFoundError:
        pass
    _credenciales_cache.clear()


def config_cliente() -> Optional[dict]:
    """Lo que la app necesita para iniciar Firebase (no es secreto)."""
    c = leer_ajustes().get("cliente")
    return c if isinstance(c, dict) and c.get("app_id") else None


def _cuenta() -> Optional[dict]:
    c = leer_ajustes().get("cuenta")
    return c if isinstance(c, dict) and c.get("private_key") else None


def configurado() -> bool:
    return bool(config_cliente() and _cuenta())


def estado() -> dict:
    """Resumen para la pantalla Sistema → Avisos (sin la clave privada)."""
    a = leer_ajustes()
    cli = config_cliente()
    cta = _cuenta()
    return {
        "configurado": bool(cli and cta),
        "cliente": bool(cli),
        "cuenta": bool(cta),
        "proyecto": (cli or {}).get("project_id") or (cta or {}).get("project_id") or "",
        "cuenta_correo": (cta or {}).get("client_email") or "",
        "proyectos_distintos": bool(cli and cta and cli.get("project_id") != cta.get("project_id")),
        "guardado_en": a.get("guardado_en") or "",
    }


class ArchivoInvalido(ValueError):
    pass


def _cliente_de_google_services(datos: dict) -> dict:
    info = datos.get("project_info") or {}
    clientes = datos.get("client") or []
    elegido = None
    paquetes = []
    for c in clientes:
        ci = (c or {}).get("client_info") or {}
        pkg = ((ci.get("android_client_info") or {}).get("package_name")) or ""
        paquetes.append(pkg)
        if pkg == PAQUETE_APP:
            elegido = c
            break
    if not elegido:
        raise ArchivoInvalido(
            "Este archivo es de otra app (" + (", ".join(p for p in paquetes if p) or "sin nombre") + "). "
            f"En Firebase, la app Android debe llamarse exactamente {PAQUETE_APP}.")
    app_id = ((elegido.get("client_info") or {}).get("mobilesdk_app_id")) or ""
    llaves = elegido.get("api_key") or []
    api_key = (llaves[0] or {}).get("current_key", "") if llaves else ""
    if not (app_id and api_key and info.get("project_id") and info.get("project_number")):
        raise ArchivoInvalido("Al archivo google-services.json le faltan datos. Descárguelo de nuevo en Firebase.")
    return {"app_id": app_id, "api_key": api_key, "project_id": info["project_id"],
            "sender_id": str(info["project_number"])}


def leer_archivo(texto: str) -> tuple[str, dict]:
    """Reconoce cuál de los dos archivos subió el propietario.

    Devuelve ``("cliente", {...})`` para google-services.json o
    ``("cuenta", {...})`` para la clave de la cuenta de servicio."""
    try:
        datos = json.loads(texto)
    except ValueError:
        raise ArchivoInvalido("No es un archivo JSON. Suba el archivo tal cual lo descargó de Firebase.")
    if not isinstance(datos, dict):
        raise ArchivoInvalido("El archivo no tiene el formato esperado.")
    if datos.get("type") == "service_account":
        if not (datos.get("private_key") and datos.get("client_email") and datos.get("project_id")):
            raise ArchivoInvalido("A la clave de la cuenta de servicio le faltan datos. Genere una nueva en Firebase.")
        return "cuenta", datos
    if "project_info" in datos and "client" in datos:
        return "cliente", _cliente_de_google_services(datos)
    raise ArchivoInvalido(
        "No reconozco este archivo. Debe ser google-services.json o la clave de la cuenta de servicio (.json).")


def guardar_parte(tipo: str, datos: dict) -> None:
    a = leer_ajustes()
    a[tipo] = datos
    a["guardado_en"] = datetime.now().isoformat(timespec="seconds")
    _escribir_ajustes(a)


# ----------------------------------------------------------------- envío
def _token_acceso(cuenta: Optional[dict] = None) -> str:
    """Token OAuth2 de corta vida firmado con la cuenta de servicio."""
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    cuenta = cuenta or _cuenta()
    if not cuenta:
        raise RuntimeError("Firebase sin configurar")
    with _bloqueo:
        clave = cuenta.get("client_email", "") + cuenta.get("private_key_id", "")
        cred = _credenciales_cache.get(clave)
        if cred is None:
            cred = service_account.Credentials.from_service_account_info(cuenta, scopes=[_ALCANCE])
            _credenciales_cache.clear()
            _credenciales_cache[clave] = cred
        if not cred.valid:
            cred.refresh(Request())
        return cred.token


def probar_cuenta(cuenta: dict) -> Optional[str]:
    """None si Google acepta la clave; si no, el error en palabras simples."""
    try:
        _token_acceso(cuenta)
        return None
    except Exception as e:  # red, clave revocada, reloj, etc.
        logger.warning("Firebase: la cuenta de servicio no sirvió: %s", e)
        return "Google no aceptó esta clave. Genere una nueva en Firebase → Cuentas de servicio y súbala otra vez."


def enviar(token_fcm: str, titulo: str, cuerpo: str, url: str = "/", tag: str = "bitacora-push",
           urgente: bool = False) -> str:
    """Envía un aviso a un celular. Devuelve "ok", "vencido" (ese código ya
    no sirve: borrarlo) o "error"."""
    import requests

    cuenta = _cuenta()
    if not cuenta:
        return "error"
    mensaje = {
        "message": {
            "token": token_fcm,
            # Solo datos: la app arma la notificación (canal, ícono, abrir la
            # pantalla correcta) igual con la app abierta o cerrada.
            "data": {"titulo": titulo[:200], "cuerpo": cuerpo[:1000], "url": url or "/",
                     "tag": tag or "bitacora-push", "urgente": "1" if urgente else "0"},
            "android": {"priority": "HIGH", "ttl": f"{TTL_SEGUNDOS}s"},
        }
    }
    try:
        r = requests.post(
            f"https://fcm.googleapis.com/v1/projects/{cuenta['project_id']}/messages:send",
            headers={"Authorization": "Bearer " + _token_acceso(cuenta)},
            json=mensaje, timeout=15,
        )
    except Exception as e:
        logger.warning("Firebase: no se pudo enviar: %s", e)
        return "error"
    if r.status_code == 200:
        return "ok"
    texto = r.text or ""
    if r.status_code == 404 or "UNREGISTERED" in texto or (
            r.status_code == 400 and "registration token" in texto.lower()):
        return "vencido"
    logger.warning("Firebase: respuesta %s: %s", r.status_code, texto[:300])
    return "error"
