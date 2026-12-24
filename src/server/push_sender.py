"""Envío de Web Push real (VAPID) a los navegadores suscritos en
``push_suscripciones``.

Antes de este módulo no existía ningún envío real: el frontend nunca
llamaba a ``pushManager.subscribe()`` (no había llave VAPID con qué), así
que la tabla solo guardaba endpoints de relleno (``pwa-local://...``) y
las "notificaciones" solo se mostraban localmente mientras la pestaña
seguía abierta. Con ``VAPID_PUBLIC_KEY``/``VAPID_PRIVATE_KEY`` configuradas
y el frontend suscribiéndose de verdad, este módulo entrega la notificación
aunque el navegador esté cerrado (Web Push estándar).
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional

from . import fcm_sender

logger = logging.getLogger("bitacora.push_sender")

try:
    from pywebpush import WebPushException, webpush
except ImportError:  # pywebpush es una dependencia opcional en dev sin .venv actualizado
    webpush = None  # type: ignore[assignment]

    class WebPushException(Exception):  # type: ignore[no-redef]
        response = None


# Cuánto guarda el push service (FCM/Mozilla) un aviso si el celular no
# está conectado en ese momento. pywebpush manda TTL=0 por defecto: el aviso
# se descarta si el celular está dormido o con la app cerrada, y solo llegaba
# con la app abierta. 24 h cubre una noche sin señal en la finca.
PUSH_TTL_SEGUNDOS = 24 * 3600


def url_con_aviso(url: str, titulo: str, cuerpo: str) -> str:
    """Le agrega a la dirección del aviso su título y texto (at/ac), para que
    al tocarlo la app los muestre en pantalla: la notificación desaparece al
    tocarla y antes no alcanzaba a leerse."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    partes = urlsplit(url or "/")
    if partes.scheme or partes.netloc or not (partes.path or "/").startswith("/"):
        return url or "/"
    q = [(k, v) for k, v in parse_qsl(partes.query, keep_blank_values=True) if k not in ("at", "ac")]
    q += [("at", (titulo or "")[:200]), ("ac", (cuerpo or "")[:1000])]
    return urlunsplit(("", "", partes.path or "/", urlencode(q), ""))


def vapid_configurado() -> bool:
    """True si hay llaves VAPID y pywebpush disponible para enviar de verdad."""
    return bool(webpush is not None and os.getenv("VAPID_PRIVATE_KEY") and os.getenv("VAPID_CLAIMS_EMAIL"))


def enviar_push(
    db,
    titulo: str,
    cuerpo: str,
    url: str = "/",
    tag: str = "bitacora-push",
    icono: str = "/static/icon-192.png",
    excluir_user_id: Optional[Any] = None,
    user_ids: Optional[list] = None,
    urgente: bool = False,
) -> dict[str, int]:
    """Envía una notificación Web Push a todos los suscriptores guardados.

    ``excluir_user_id``: no notificar al propio autor del evento (ej. quien
    escribió el mensaje de chat no necesita que le avisen de su propio
    mensaje). Nunca lanza -- si pywebpush no está instalado o faltan las
    llaves VAPID, registra el aviso en el log y devuelve un resumen en
    ceros, para que el llamador (ej. el endpoint de chat) no falle por
    esto. Limpia automáticamente las suscripciones que el push service
    reporta como vencidas (404/410 Gone), para no reintentar sobre
    endpoints muertos en cada mensaje nuevo.

    ``user_ids``: enviar solo a esos usuarios (``None`` en la lista = las
    suscripciones sin usuario, de la contraseña maestra). ``urgente``: el
    service worker la deja fija en pantalla y vibra más (sw.js).
    """
    resumen = {"enviados": 0, "fallidos": 0, "vencidas_limpiadas": 0}

    hay_vapid = vapid_configurado()
    hay_fcm = fcm_sender.configurado()
    if not hay_vapid and not hay_fcm:
        logger.debug("enviar_push: sin VAPID ni Firebase configurados; se omite el envío.")
        return resumen

    url = url_con_aviso(url, titulo, cuerpo)
    priv = os.getenv("VAPID_PRIVATE_KEY", "")
    email = os.getenv("VAPID_CLAIMS_EMAIL", "")
    payload = json.dumps({"titulo": titulo, "cuerpo": cuerpo, "url": url, "tag": tag, "icono": icono,
                          "urgente": bool(urgente)})

    try:
        suscripciones = db.listar_push_suscripciones(excluir_user_id=excluir_user_id, solo_user_ids=user_ids)
    except Exception:
        logger.exception("enviar_push: no se pudo leer push_suscripciones")
        return resumen

    for fila in suscripciones:
        endpoint = fila.get("endpoint") or ""
        if endpoint.startswith(fcm_sender.PREFIJO):
            # Celular con la app Android: aviso nativo por Firebase.
            if not hay_fcm:
                continue
            res = fcm_sender.enviar(endpoint[len(fcm_sender.PREFIJO):], titulo, cuerpo, url=url, tag=tag,
                                    urgente=urgente)
            if res == "ok":
                resumen["enviados"] += 1
            elif res == "vencido":
                try:
                    db.eliminar_push_suscripcion(endpoint)
                    resumen["vencidas_limpiadas"] += 1
                except Exception:
                    logger.exception("enviar_push: no se pudo limpiar código de Firebase vencido")
            else:
                resumen["fallidos"] += 1
            continue
        if not hay_vapid:
            continue
        p256dh = fila.get("p256dh")
        auth = fila.get("auth")
        if not endpoint.startswith("http") or not p256dh or not auth:
            # Endpoints de relleno (pwa-local://...) de antes de que existiera
            # una suscripción real, o filas incompletas: no hay a dónde enviar.
            continue
        sub_info = {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}
        try:
            webpush(
                subscription_info=sub_info,
                data=payload,
                vapid_private_key=priv,
                vapid_claims={"sub": f"mailto:{email}"},
                ttl=PUSH_TTL_SEGUNDOS,
                headers={"Urgency": "high" if urgente else "normal"},
            )
            resumen["enviados"] += 1
        except WebPushException as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status in (404, 410):
                try:
                    db.eliminar_push_suscripcion(endpoint)
                    resumen["vencidas_limpiadas"] += 1
                except Exception:
                    logger.exception("enviar_push: no se pudo limpiar suscripción vencida")
            else:
                resumen["fallidos"] += 1
                logger.warning("enviar_push: fallo enviando a %s...: %s", endpoint[:40], e)
        except Exception as e:
            resumen["fallidos"] += 1
            logger.warning("enviar_push: error inesperado: %s", e)

    return resumen
