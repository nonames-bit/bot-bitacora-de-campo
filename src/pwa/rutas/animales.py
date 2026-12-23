"""Ficha y datos de cada animal, ordeño, lote de ordeño, inventario y genética.

Rutas registradas sobre la app de ``crear_app`` (ver src/pwa/app.py).
"""
from __future__ import annotations

import logging
from flask import jsonify, request, session
from ...engine import lactancia as _lactancia
from ...engine.calidad_datos import avisos_al_guardar as _avisos_al_guardar
from ...engine.genetic_engine import CATALOGO_RAZAS_PREDEFINIDAS as _CATALOGO_RAZAS_PREDEFINIDAS
from ...engine.genetic_engine import generar_resumen_zootecnico as _generar_resumen_zootecnico
from ...engine.genetic_engine import normalizar_nombre_raza as _normalizar_nombre_raza
from ...engine.resumen_animal import resumen_animal as _resumen_animal
from ...db.database import Database
from ..app import (  # helpers de módulo compartidos (ver src/pwa/app.py)
    _db,
    _error_interno,
    _es_imagen_valida,
    _invalidar_tareas,
    datos_ficha,
    datos_genetica,
    datos_inventario,
    datos_poblacion,
)

# Mismo logger que src/pwa/app.py: los mensajes salen igual que antes.
logger = logging.getLogger("src.pwa.app")


def registrar(app, ctx, h):
    _rol_actual = h._rol_actual
    db_path = ctx.db_path

    @app.get("/api/ficha/<tag>")
    def api_ficha(tag):
        out = datos_ficha(tag, db_path)
        out["rol"] = _rol_actual()
        return jsonify(out)

    @app.get("/api/animal/<tag>/resumen")
    def api_animal_resumen(tag):
        """Resumen corto del animal para confirmar el arete en Registrar
        (edad, estado, preñez, ordeño, potrero, último peso, cría al pie)."""
        db_r = _db(db_path)
        try:
            return jsonify(_resumen_animal(db_r, tag))
        except Exception:
            logger.exception("Error al armar el resumen del animal %s", tag)
            return _error_interno(500)
        finally:
            try:
                db_r.close()
            except Exception:
                pass

    @app.get("/api/sin-senal/resumenes")
    def api_resumenes_sin_senal():
        """El resumen de TODOS los animales activos en una sola respuesta,
        para que el celular los guarde y los muestre sin señal en el potrero
        (Jaime, 2026-12-23). La app lo pide sola cada pocas horas cuando hay
        señal (static/js/53-sin-senal.js); es inventario presente, así que
        solo ACTIVO."""
        db_r = _db(db_path)
        try:
            filas = db_r.query(
                "SELECT tag FROM animales WHERE estado = 'ACTIVO' "
                "AND tag IS NOT NULL AND TRIM(tag) <> '' ORDER BY tag"
            )
            animales = []
            for fila in filas:
                try:
                    r = _resumen_animal(db_r, fila["tag"])
                except Exception:
                    logger.exception("Resumen sin señal falló para %s", fila["tag"])
                    continue
                if r.get("existe"):
                    animales.append(r)
            return jsonify({"ok": True, "animales": animales})
        except Exception:
            logger.exception("Error al armar los resúmenes para usar sin señal")
            return _error_interno(500)
        finally:
            try:
                db_r.close()
            except Exception:
                pass

    def _campo_texto(datos, nombre):
        v = datos.get(nombre)
        if v is None:
            return None
        v = str(v).strip()
        return v or None

    def _aplicar_descarte_cuartos(db_a, tag, datos):
        """Marca de descarte y cuartos funcionales: solo se tocan si vienen
        en el JSON (así un cliente viejo que no los manda no los borra)."""
        if "para_descarte" in datos:
            db_a.marcar_descarte(tag, bool(datos.get("para_descarte")),
                                 motivo=datos.get("descarte_motivo"))
        if "cuartos_funcionales" in datos:
            db_a.fijar_cuartos(tag, datos.get("cuartos_funcionales"))

    @app.post("/api/animal")
    def api_animal_crear():
        """Crea un animal nuevo (datos maestros: identidad y genealogía) sin
        pasar por un evento de campo -- hasta ahora los animales solo se
        creaban implícitamente al registrar un parto/pesaje/etc."""
        if _rol_actual() not in ("OWNER", "ADMIN"):
            return jsonify({"ok": False, "error": "Acceso denegado. Se requiere rol ADMIN o OWNER."}), 403
        datos = request.get_json(silent=True) or {}
        tag = str(datos.get("tag") or "").strip()
        if not tag:
            return jsonify({"ok": False, "error": "El arete/tag es obligatorio."}), 400
        db_a = _db(db_path)
        try:
            if db_a.animal_id(tag) is not None:
                return jsonify({"ok": False, "error": f"Ya existe un animal con el tag '{tag}'. Use editar en su lugar."}), 409
            db_a.registrar_animal(
                tag,
                nombre=_campo_texto(datos, "nombre"), sexo=_campo_texto(datos, "sexo"),
                raza=_campo_texto(datos, "raza"), fecha_nacimiento=_campo_texto(datos, "fecha_nacimiento"),
                madre_tag=_campo_texto(datos, "madre_tag"), padre_tag=_campo_texto(datos, "padre_tag"),
                potrero=_campo_texto(datos, "potrero"), estado=_campo_texto(datos, "estado") or "ACTIVO",
                notas=_campo_texto(datos, "notas"), hierro=_campo_texto(datos, "hierro"),
                chip=_campo_texto(datos, "chip"), color=_campo_texto(datos, "color"),
            )
            _aplicar_descarte_cuartos(db_a, tag, datos)
            return jsonify({"ok": True, "tag": tag})
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        except Exception as e:
            logger.exception("Error al crear animal %s: %s", tag, e)
            return _error_interno(500)
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.put("/api/animal/<tag>")
    def api_animal_editar(tag):
        """Edita los datos maestros de un animal existente (nombre, sexo,
        raza, nacimiento, padres, potrero, hierro, chip, color, notas). El
        tag no se puede cambiar aquí (identidad del registro); el estado
        tampoco -- venta/muerte tienen su propio flujo dedicado en Captura y
        no deben editarse a mano para no perder la trazabilidad."""
        if _rol_actual() not in ("OWNER", "ADMIN"):
            return jsonify({"ok": False, "error": "Acceso denegado. Se requiere rol ADMIN o OWNER."}), 403
        datos = request.get_json(silent=True) or {}
        db_a = _db(db_path)
        try:
            if db_a.animal_id(tag) is None:
                return jsonify({"ok": False, "error": f"No existe ningún animal con el tag '{tag}'."}), 404
            db_a.registrar_animal(
                tag,
                nombre=_campo_texto(datos, "nombre"), sexo=_campo_texto(datos, "sexo"),
                raza=_campo_texto(datos, "raza"), fecha_nacimiento=_campo_texto(datos, "fecha_nacimiento"),
                madre_tag=_campo_texto(datos, "madre_tag"), padre_tag=_campo_texto(datos, "padre_tag"),
                potrero=_campo_texto(datos, "potrero"),
                notas=_campo_texto(datos, "notas"), hierro=_campo_texto(datos, "hierro"),
                chip=_campo_texto(datos, "chip"), color=_campo_texto(datos, "color"),
            )
            _aplicar_descarte_cuartos(db_a, tag, datos)
            return jsonify({"ok": True, "tag": tag})
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        except Exception as e:
            logger.exception("Error al editar animal %s: %s", tag, e)
            return _error_interno(500)
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.post("/api/animal/<tag>/foto")
    def api_animal_foto_subir(tag):
        """Sube o actualiza la foto de perfil de un animal desde la ficha.
        Guarda la imagen en media/ y registra la entrada en fotos para que
        se convierta de inmediato en la foto principal."""
        if _rol_actual() not in ("OWNER", "ADMIN", "MAYORDOMO", "TRABAJADOR"):
            return jsonify({"ok": False, "error": "Acceso denegado. Se requiere un rol activo de campo o administración."}), 403

        datos = request.get_json(silent=True) or {}
        foto_b64 = datos.get("foto_base64")
        caption = str(datos.get("caption") or f"Foto de perfil · {tag}").strip()
        # Lado de la galería (izquierdo, derecho, cara, atrás). Sin lado es
        # la foto de perfil de siempre y queda como principal.
        vista = str(datos.get("vista") or "").strip().upper() or None
        if vista and vista not in Database.VISTAS_FOTO:
            return jsonify({"ok": False, "error": "Lado de la foto no válido."}), 400

        if not foto_b64 or not isinstance(foto_b64, str):
            return jsonify({"ok": False, "error": "No se recibió ninguna imagen o el formato no es válido."}), 400

        import base64
        import os
        import re
        import time
        import uuid
        from .. import app as _base

        if "," in foto_b64:
            foto_b64 = foto_b64.split(",", 1)[1]

        try:
            raw_bytes = base64.b64decode(foto_b64)
        except Exception:
            return jsonify({"ok": False, "error": "Error al decodificar la imagen en base64."}), 400

        if not raw_bytes or not _es_imagen_valida(raw_bytes):
            return jsonify({"ok": False, "error": "El archivo enviado no es una imagen válida reconocible."}), 400

        db_a = _db(db_path)
        try:
            aid = db_a.animal_id(tag)
            if aid is None:
                return jsonify({"ok": False, "error": f"No existe ningún animal con el arete/tag '{tag}'."}), 404

            media_dir_abs = os.path.join(_base.RAIZ_PROYECTO, _base.MEDIA_DIR_DEFAULT) if not os.path.isabs(_base.MEDIA_DIR_DEFAULT) else _base.MEDIA_DIR_DEFAULT
            os.makedirs(media_dir_abs, exist_ok=True)

            tag_clean = re.sub(r"[^A-Za-z0-9_-]+", "_", str(tag))
            ts = int(time.time())
            rnd = uuid.uuid4().hex[:6]
            fname = f"perfil_{tag_clean}_{ts}_{rnd}.jpg"
            dest_file = os.path.join(media_dir_abs, fname)

            with open(dest_file, "wb") as f_out:
                f_out.write(raw_bytes)

            ruta_rel = os.path.join("media", fname).replace("\\", "/")
            uid_user = session.get("user_id")
            hoy_iso = time.strftime("%Y-%m-%d")
            usuario_nombre = session.get("nombre") or _rol_actual() or "Usuario"

            # Derecho, cara y atrás no le quitan el puesto a la principal; el
            # lado izquierdo (el de la foto de perfil) o una foto sin lado sí.
            if vista and vista != "IZQ":
                db_a.fijar_principal_actual(aid)
            fid = db_a.registrar_foto(
                ruta=ruta_rel,
                animal_tag=tag,
                fecha=hoy_iso,
                caption=caption,
                user_id=uid_user,
                notas=f"Actualización de foto de perfil desde ficha PWA ({usuario_nombre})",
                vista=vista,
            )
            if not vista or vista == "IZQ":
                db_a.marcar_foto_principal(aid, fid)

            return jsonify({
                "ok": True,
                "tag": tag,
                "foto_id": fid,
                "url": f"/media/{fname}",
                "caption": caption,
                "vista": vista,
                "mensaje": f"Foto de perfil de {tag} actualizada exitosamente.",
            })
        except Exception as e:
            logger.exception("Error al guardar foto de perfil de %s: %s", tag, e)
            return _error_interno(500)
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.post("/api/animal/<tag>/foto/<int:foto_id>/principal")
    def api_animal_foto_principal(tag, foto_id):
        """Pone una foto del animal como la principal (la de la ficha, Buscar
        por foto y Contar por potrero)."""
        if _rol_actual() not in ("OWNER", "ADMIN", "MAYORDOMO", "TRABAJADOR"):
            return jsonify({"ok": False, "error": "Acceso denegado."}), 403
        db_a = _db(db_path)
        try:
            aid = db_a.animal_id(tag)
            if aid is None:
                return jsonify({"ok": False, "error": f"No existe ningún animal con el arete/tag '{tag}'."}), 404
            if not db_a.marcar_foto_principal(aid, foto_id):
                return jsonify({"ok": False, "error": "Esa foto no es de este animal."}), 404
            return jsonify({"ok": True, "tag": tag, "foto_id": foto_id})
        except Exception as e:
            logger.exception("Error al marcar foto principal de %s: %s", tag, e)
            return _error_interno(500)
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.get("/api/animal/<tag>/composicion")
    def api_animal_composicion_get(tag):
        """Devuelve la composición racial y fracciones zootécnicas de un animal."""
        db_a = _db(db_path)
        try:
            from ...engine.genetic_engine import generar_resumen_zootecnico
            aid = db_a.animal_id(tag)
            if aid is None:
                return jsonify({"ok": False, "error": f"No existe animal '{tag}'"}), 404
            comp = db_a.obtener_composicion_racial(aid)
            resumen = generar_resumen_zootecnico(comp)
            return jsonify({
                "ok": True,
                "tag": tag,
                "composicion": comp,
                "resumen": resumen,
            })
        except Exception as e:
            logger.exception("Error al consultar composicion de %s: %s", tag, e)
            return _error_interno(500)
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.post("/api/animal/<tag>/composicion")
    def api_animal_composicion_post(tag):
        """Guarda la composición racial manual (multi-raza con porcentajes) de un animal."""
        if _rol_actual() not in ("OWNER", "ADMIN"):
            return jsonify({"ok": False, "error": "Acceso denegado. Se requiere rol ADMIN o OWNER."}), 403
        datos = request.get_json(silent=True) or {}
        comp_lista = datos.get("composicion") or []
        if not comp_lista:
            return jsonify({"ok": False, "error": "Debe especificar al menos una raza con porcentaje."}), 400

        db_a = _db(db_path)
        try:
            aid = db_a.animal_id(tag)
            if aid is None:
                return jsonify({"ok": False, "error": f"No existe animal '{tag}'"}), 404
            ok = db_a.guardar_composicion_racial(
                aid,
                comp_lista,
                registrado_por=session.get("user_id"),
                actualizar_string_raza=True,
            )
            if not ok:
                return jsonify({"ok": False, "error": "No se pudo guardar la composición. Verifique porcentajes válidos."}), 400
            comp = db_a.obtener_composicion_racial(aid)
            resumen = _generar_resumen_zootecnico(comp)
            return jsonify({
                "ok": True,
                "tag": tag,
                "composicion": comp,
                "resumen": resumen,
                "mensaje": "Composición genética actualizada correctamente.",
            })
        except Exception as e:
            logger.exception("Error al guardar composicion de %s: %s", tag, e)
            return _error_interno(500)
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.post("/api/potrero/<int:pid>/ordeno")
    def api_potrero_ordeno(pid):
        """Marca un potrero como lote de ordeño (true), no ordeño (false) o
        automático (null). Ver engine/lactancia.py."""
        if _rol_actual() not in ("OWNER", "ADMIN"):
            return jsonify({"ok": False, "error": "Acceso denegado. Se requiere rol ADMIN o OWNER."}), 403
        datos = request.get_json(silent=True) or {}
        valor = datos.get("valor")
        if valor not in (True, False, None):
            return jsonify({"ok": False, "error": "valor debe ser true, false o null."}), 400
        db_p = _db(db_path)
        try:
            if not db_p.query_one("SELECT 1 FROM potreros WHERE id = ?", (pid,)):
                return jsonify({"ok": False, "error": "Potrero no encontrado."}), 404
            _lactancia.marcar_potrero_ordeno(db_p, pid, valor)
            _invalidar_tareas()
            return jsonify({"ok": True})
        except Exception:
            logger.exception("Error al marcar potrero de ordeño %s", pid)
            return _error_interno(500)
        finally:
            db_p.close()

    @app.post("/api/animal/<tag>/pausa-ordeno")
    def api_animal_pausa_ordeno(tag):
        """Marca que la vaca <tag> dejó de ordeñarse TEMPORALMENTE (ej. se
        soltó el ternero con la vaca porque nació flaco), sin secarla -- ver
        Database.registrar_pausa_ordeno. Afecta el promedio litros/vaca/día
        del recibo de quincena (Leche), no el estado de lactancia."""
        datos = request.get_json(silent=True) or {}
        db_a = _db(db_path)
        try:
            if db_a.animal_id(tag) is None:
                return jsonify({"ok": False, "error": f"No existe ningún animal con el tag '{tag}'."}), 404
            db_a.registrar_pausa_ordeno(
                tag, fecha_inicio=datos.get("fecha"), motivo=_campo_texto(datos, "motivo"),
                notas=_campo_texto(datos, "notas"), registrado_por=session.get("user_id"),
            )
            return jsonify({"ok": True})
        except Exception as e:
            logger.exception("Error al pausar ordeño de %s: %s", tag, e)
            return _error_interno(500)
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.post("/api/animal/<tag>/reanudar-ordeno")
    def api_animal_reanudar_ordeno(tag):
        """Cierra la pausa de ordeño abierta de la vaca <tag> -- vuelve a
        contarse como vaca que se está ordeñando de verdad."""
        datos = request.get_json(silent=True) or {}
        db_a = _db(db_path)
        try:
            if db_a.animal_id(tag) is None:
                return jsonify({"ok": False, "error": f"No existe ningún animal con el tag '{tag}'."}), 404
            db_a.reanudar_ordeno(tag, fecha_fin=datos.get("fecha"), registrado_por=session.get("user_id"))
            return jsonify({"ok": True})
        except Exception as e:
            logger.exception("Error al reanudar ordeño de %s: %s", tag, e)
            return _error_interno(500)
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.post("/api/animal/rectificar-tag")
    def api_animal_rectificar_tag():
        """Proceso especial para rectificar o corregir el número/chapeta de un animal
        (ej. cuando se leyó mal en campo: JA83 era en realidad JA88).
        RESERVADO EXCLUSIVAMENTE AL PROPIETARIO (OWNER).
        """
        if _rol_actual() != "OWNER":
            return jsonify({
                "ok": False,
                "error": "Acceso denegado. Este proceso especial de rectificación de chapeta está reservado exclusivamente para el Propietario (OWNER)."
            }), 403

        datos = request.get_json(silent=True) or request.form or {}
        tag_actual = (datos.get("tag_actual") or "").strip()
        tag_nuevo = (datos.get("tag_nuevo") or "").strip()
        fusionar = bool(datos.get("fusionar_si_existe"))

        if not tag_actual or not tag_nuevo:
            return jsonify({"ok": False, "error": "Debe especificar 'tag_actual' y 'tag_nuevo'."}), 400

        db_r = _db(db_path)
        try:
            res = db_r.rectificar_tag_animal(
                tag_actual=tag_actual,
                tag_nuevo=tag_nuevo,
                fusionar_si_existe=fusionar,
                usuario_id=session.get("user_id")
            )
            status_code = 200 if res.get("ok") else (409 if res.get("requiere_confirmacion_fusion") else 400)
            return jsonify(res), status_code
        except Exception as e:
            logger.exception("Error al rectificar tag %s -> %s: %s", tag_actual, tag_nuevo, e)
            return _error_interno(500)
        finally:
            try:
                db_r.close()
            except Exception:
                pass

    @app.get("/api/cria-activa")
    def api_cria_activa():
        """Resuelve la cría ACTIVA sin destetar de una vaca, para Captura >
        Destete (el operario busca por el arete de la VACA, no de la cría)."""
        vaca = (request.args.get("vaca") or "").strip()
        if not vaca:
            return jsonify({"encontrada": False, "error": "Falta el parámetro 'vaca'."}), 400
        db_c = _db(db_path)
        try:
            # ?al_pie=1 (Venta): además debe seguir al pie (madre no secada
            # después del parto). Destete y Secado no lo usan.
            if request.args.get("al_pie"):
                cria = db_c.cria_al_pie_de_madre(vaca)
            else:
                cria = db_c.cria_activa_de_madre(vaca)
            if cria:
                return jsonify({"encontrada": True, "cria_tag": cria["tag"], "fecha_nacimiento": cria.get("fecha_nacimiento")})
            return jsonify({"encontrada": False})
        except Exception:
            logger.exception("Error al resolver cría activa de la vaca %s", vaca)
            return jsonify({"encontrada": False, "error": "Error interno."}), 500
        finally:
            try:
                db_c.close()
            except Exception:
                pass

    @app.get("/api/inventario")
    def api_inventario():
        out = datos_inventario(db_path)
        out["rol"] = _rol_actual()
        return jsonify(out)

    @app.get("/api/poblacion")
    def api_poblacion():
        out = datos_poblacion(db_path)
        out["rol"] = _rol_actual()
        return jsonify(out)

    @app.get("/api/genetica")
    def api_genetica():
        out = datos_genetica(db_path)
        out["rol"] = _rol_actual()
        return jsonify(out)

    @app.get("/api/genetica/simular-cruce")
    def api_genetica_simular_cruce():
        """Simula la composición genética de la cría resultante de cruzar una madre y un padre/pajuela."""
        madre = request.args.get("madre")
        padre = request.args.get("padre")
        if not madre or not padre:
            return jsonify({"ok": False, "error": "Se requieren parámetros 'madre' y 'padre'."}), 400
        db_a = _db(db_path)
        try:
            comp_cria, resumen = db_a.calcular_composicion_cruce_animales(madre, padre)
            return jsonify({
                "ok": True,
                "madre": madre,
                "padre": padre,
                "cria_composicion": comp_cria,
                "cria_resumen": resumen,
            })
        except Exception as e:
            logger.exception("Error al simular cruce genético: %s", e)
            return _error_interno(500)
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.get("/api/genetica/catalogo-razas")
    def api_genetica_catalogo_razas():
        """Devuelve el catálogo de razas predefinidas unificado y normalizado sin duplicados."""
        db_a = _db(db_path)
        try:
            filas = db_a.query("SELECT DISTINCT raza FROM composicion_racial WHERE raza IS NOT NULL AND raza != ''")
            razas_db = []
            for r in filas:
                norm = _normalizar_nombre_raza(r["raza"])
                if norm:
                    razas_db.append(norm)
            filas_an = db_a.query("SELECT DISTINCT raza FROM animales WHERE raza IS NOT NULL AND raza != ''")
            for r in filas_an:
                val = (r["raza"] or "").strip()
                if val and "+" not in val and "%" not in val and "/" not in val:
                    norm = _normalizar_nombre_raza(val)
                    if norm:
                        razas_db.append(norm)
            todas = list(dict.fromkeys(_CATALOGO_RAZAS_PREDEFINIDAS + razas_db))
            todas.sort()
            return jsonify({"ok": True, "razas": todas})
        except Exception:
            return jsonify({"ok": True, "razas": sorted(list(dict.fromkeys(_CATALOGO_RAZAS_PREDEFINIDAS)))})
        finally:
            try:
                db_a.close()
            except Exception:
                pass

    @app.post("/api/verificar-registro")
    def api_verificar_registro():
        """Avisos antes de guardar un parto, celo, servicio o palpación que
        no cuadra (engine/calidad_datos.py). Solo avisa: no guarda ni
        bloquea. Si algo falla responde sin avisos para no frenar el registro."""
        datos = request.get_json(silent=True) or {}
        payload = datos.get("payload") or {}
        tag = payload.get("vaca_tag") or payload.get("animal_tag") or payload.get("tag")
        db_v = _db(db_path)
        try:
            avisos = _avisos_al_guardar(db_v, datos.get("tipo"), tag, datos.get("fecha"), payload)
            return jsonify({"ok": True, "avisos": avisos})
        except Exception:
            logger.error("verificar-registro fallo", exc_info=True)
            return jsonify({"ok": True, "avisos": []})
        finally:
            try:
                db_v.close()
            except Exception:
                pass
