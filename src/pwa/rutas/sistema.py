"""Estado del sistema, logs, GPS, telemetría y mapa.

Rutas registradas sobre la app de ``crear_app`` (ver src/pwa/app.py).
"""
from __future__ import annotations

import os
import shutil
import sys
from datetime import date
import logging
from flask import jsonify, request, send_file, session
from .. import app as _base
from ...engine import respaldos as _respaldos
from ...engine import revision as _revision
from ...engine.dashboard_data import _filas_dict
from ...integrations import correo_facturas as _correo
from ...utils import to_date
from ..app import (  # helpers de módulo compartidos (ver src/pwa/app.py)
    _db,
    _invalidar_tareas,
)

# Mismo logger que src/pwa/app.py: los mensajes salen igual que antes.
logger = logging.getLogger("src.pwa.app")


def registrar(app, ctx, h):
    _rol_actual = h._rol_actual
    db_path = ctx.db_path
    users_file = ctx.users_file

    @app.get("/api/sistema")
    def api_sistema():
        if _rol_actual() != "OWNER":
            return jsonify({"error": "Acceso denegado. Se requiere rol OWNER (Propietario)."}), 403

        db_inst = _db(db_path)
        try:
            try:
                try:
                    from ...server.formatters import formatear_tablero_sistema
                    from ...server.auth import Auth
                except ImportError:
                    from src.server.formatters import formatear_tablero_sistema  # type: ignore
                    from src.server.auth import Auth  # type: ignore
                auth_inst = Auth(users_file)
                texto_sistema = formatear_tablero_sistema(db_inst, auth_inst, db_path)
            except Exception as e:
                texto_sistema = f"Error al formatear tablero del sistema: {e}"

            import platform
            info_vps = {
                "so": platform.platform(),
                "python": platform.python_version(),
            }
            try:
                import psutil
                mem = psutil.virtual_memory()
                ruta_disco = "/" if hasattr(os, "statvfs") or sys.platform != "win32" else "C:\\"
                disk = psutil.disk_usage(ruta_disco)
                info_vps["ram_total_mb"] = mem.total // (1024 * 1024)
                info_vps["ram_used_mb"] = mem.used // (1024 * 1024)
                info_vps["ram_pct"] = round(mem.percent, 1)
                info_vps["disk_total_gb"] = round(disk.total / (1024**3), 1)
                info_vps["disk_used_gb"] = round(disk.used / (1024**3), 1)
                info_vps["disk_pct"] = round(disk.percent, 1)
                proc = psutil.Process(os.getpid())
                info_vps["proc_ram_mb"] = round(proc.memory_info().rss / (1024 * 1024), 1)
            except Exception:
                # Fallback sin dependencias externas (Linux /proc/meminfo y os.statvfs)
                try:
                    if os.path.exists("/proc/meminfo"):
                        mem_info = {}
                        with open("/proc/meminfo", "r", encoding="utf-8") as mf:
                            for line in mf:
                                parts = line.split(":")
                                if len(parts) == 2:
                                    k = parts[0].strip()
                                    v = parts[1].strip().split()[0]
                                    mem_info[k] = int(v)  # kB
                        if "MemTotal" in mem_info and "MemAvailable" in mem_info:
                            tot_mb = mem_info["MemTotal"] // 1024
                            avail_mb = mem_info["MemAvailable"] // 1024
                            used_mb = max(0, tot_mb - avail_mb)
                            info_vps["ram_total_mb"] = tot_mb
                            info_vps["ram_used_mb"] = used_mb
                            info_vps["ram_pct"] = round((used_mb / tot_mb) * 100, 1) if tot_mb else 0.0

                    if hasattr(os, "statvfs"):
                        st = os.statvfs("/")
                        total_gb = round((st.f_blocks * st.f_frsize) / (1024**3), 1)
                        avail_gb = round((st.f_bavail * st.f_frsize) / (1024**3), 1)
                        used_gb = round(max(0.0, total_gb - avail_gb), 1)
                        info_vps["disk_total_gb"] = total_gb
                        info_vps["disk_used_gb"] = used_gb
                        info_vps["disk_pct"] = round((used_gb / total_gb) * 100, 1) if total_gb else 0.0
                except Exception:
                    pass

            tam_bytes = os.path.getsize(db_path) if os.path.isfile(db_path) else 0
            tam_mb = round(tam_bytes / (1024 * 1024), 2)
            row_a = db_inst.query_one("SELECT COUNT(*) as n FROM animales WHERE estado = 'ACTIVO'")
            row_tot = db_inst.query_one("SELECT COUNT(*) as n FROM animales")
            termo = db_inst.query_one("SELECT * FROM termo_nitrogeno ORDER BY fecha_recarga DESC LIMIT 1")
            try:
                presencias = db_inst.obtener_usuarios_presencia()
                en_linea_cnt = sum(1 for p in presencias.values() if p.get("en_linea"))
            except Exception:
                presencias = {}
                en_linea_cnt = 0

            # 1. Sincronización Software Ganadero (SG)
            ult_sync_row = db_inst.ultimo_import_sg()
            historial_sync_rows = db_inst.query(
                "SELECT id, fecha_iso, archivo, nuevos, duplicados FROM import_sg_historial ORDER BY id DESC LIMIT 10"
            )
            sync_sg = None
            if ult_sync_row:
                d_sync = dict(ult_sync_row)
                f_iso = d_sync.get("fecha_iso")
                dias_diff = None
                tiempo_str = "Reciente"
                if f_iso:
                    try:
                        f_d = to_date(f_iso[:10])
                        if f_d:
                            diff = (date.today() - f_d).days
                            dias_diff = diff
                            if diff == 0:
                                tiempo_str = "Hoy"
                            elif diff == 1:
                                tiempo_str = "Ayer"
                            else:
                                tiempo_str = f"Hace {diff} días"
                    except Exception:
                        pass
                d_sync["tiempo_relativo"] = tiempo_str
                d_sync["dias_desde_sync"] = dias_diff
                d_sync["al_dia"] = (dias_diff is not None and dias_diff <= 7)
                sync_sg = {
                    "ultimo": d_sync,
                    "historial": [dict(r) for r in (historial_sync_rows or [])],
                }

            # 2. Auditoría de Actividad Reciente de los Demás Usuarios
            ult_eventos = db_inst.ultimos_registros(limite=35)
            actividad_reciente = []
            for ev in ult_eventos:
                r_dict = dict(ev)
                reg_por = r_dict.get("registrado_por")
                u_info = auth_inst.obtener_usuario(reg_por) if (reg_por and auth_inst) else None
                if u_info:
                    r_dict["usuario_nombre"] = u_info.get("nombre", f"Usuario #{reg_por}")
                    r_dict["usuario_rol"] = u_info.get("rol", "TRABAJADOR")
                    r_dict["usuario_avatar"] = u_info.get("avatar") or ("patron" if u_info.get("rol") == "OWNER" else "admin" if u_info.get("rol") == "ADMIN" else "vaquero")
                    r_dict["canal"] = "Telegram" if (isinstance(reg_por, int) and reg_por > 1000000) else "PWA"
                elif reg_por:
                    r_dict["usuario_nombre"] = f"Usuario #{reg_por}"
                    r_dict["usuario_rol"] = "TRABAJADOR"
                    r_dict["usuario_avatar"] = "vaquero"
                    r_dict["canal"] = "Telegram" if (isinstance(reg_por, int) and reg_por > 1000000) else "PWA"
                else:
                    r_dict["usuario_nombre"] = "Importación histórica"
                    r_dict["usuario_rol"] = "SISTEMA"
                    r_dict["usuario_avatar"] = "admin"
                    r_dict["canal"] = "Sistema"

                c_en = r_dict.get("creado_en") or r_dict.get("fecha")
                if c_en:
                    try:
                        c_clean = str(c_en).replace("T", " ")[:16]
                        r_dict["fecha_hora_fmt"] = c_clean
                    except Exception:
                        r_dict["fecha_hora_fmt"] = str(c_en)
                else:
                    r_dict["fecha_hora_fmt"] = "—"

                actividad_reciente.append(r_dict)

            return jsonify({
                "texto": texto_sistema,
                "vps": info_vps,
                "en_linea_count": en_linea_cnt,
                "presencias": list(presencias.values()) if presencias else [],
                "db": {
                    "path": db_path,
                    "tam_mb": tam_mb,
                    "activos": row_a["n"] if row_a else 0,
                    "total": row_tot["n"] if row_tot else 0,
                },
                "sync_sg": sync_sg,
                "actividad_reciente": actividad_reciente,
                "termo": dict(termo) if termo else None,
                "rol": "OWNER",
            })
        finally:
            db_inst.close()

    @app.get("/api/logs")
    def api_logs():
        if _rol_actual() != "OWNER":
            return jsonify({"error": "Acceso denegado. Se requiere rol OWNER (Propietario)."}), 403

        import subprocess
        canal = str(request.args.get("canal", "todos")).lower().strip()
        try:
            limite = min(300, max(20, int(request.args.get("n", 100))))
        except Exception:
            limite = 100

        lineas: list[str] = []

        # 1. En Linux / VPS: intentar capturar journalctl de los servicios systemd
        if sys.platform != "win32" and shutil.which("journalctl"):
            try:
                cmd = ["journalctl", "-n", str(limite), "--no-pager"]
                if canal == "telegram":
                    cmd.extend(["-u", "bitacora-bot"])
                elif canal == "pwa":
                    cmd.extend(["-u", "bitacora-pwa"])
                elif canal == "copias":
                    cmd = None
                else:  # "todos"
                    cmd.extend(["-u", "bitacora-bot", "-u", "bitacora-pwa"])

                if cmd:
                    res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                    if res.returncode == 0 and res.stdout:
                        lineas = [l.strip() for l in res.stdout.splitlines() if l.strip()]
            except Exception as e:
                logger.warning("Error ejecutando journalctl: %s", e)

        # 2. Agregar o consultar archivos de log físicos
        candidatos_log: list[str] = []
        if canal in ("copias", "todos"):
            candidatos_log.append(os.path.join(_base.RAIZ_PROYECTO, "data", "copias_import.log"))
        if canal in ("telegram", "todos"):
            candidatos_log.extend([
                os.path.join(_base.RAIZ_PROYECTO, "data", "bot.log"),
                os.path.join(_base.RAIZ_PROYECTO, "bot.log"),
                os.path.join(_base.RAIZ_PROYECTO, "data", "telegram.log"),
            ])
        if canal in ("pwa", "todos"):
            candidatos_log.extend([
                os.path.join(_base.RAIZ_PROYECTO, "data", "bitacora.log"),
                os.path.join(_base.RAIZ_PROYECTO, "bitacora.log"),
            ])

        for c in candidatos_log:
            if os.path.isfile(c):
                try:
                    with open(c, "r", encoding="utf-8", errors="replace") as f:
                        sub_lineas = [l.strip() for l in f.readlines()[-limite:] if l.strip()]
                        if canal == "todos" and lineas:
                            lineas.extend(sub_lineas[-25:])
                        else:
                            lineas.extend(sub_lineas)
                except Exception:
                    pass

        if not lineas:
            lineas = [f"Sin registros recientes disponibles para el canal '{canal}'."]

        return jsonify({"logs": lineas[-limite:], "canal": canal, "total": len(lineas), "rol": "OWNER"})

    @app.post("/api/gps/potrero")
    def api_gps_potrero():
        datos = request.get_json(silent=True) or request.form
        try:
            lat = float(datos.get("lat"))
            lon = float(datos.get("lon"))
        except (TypeError, ValueError):
            return jsonify({"error": "lat y lon deben ser números válidos."}), 400

        db_gps = _db(db_path)
        try:
            det = db_gps.detectar_potrero_gps(lat, lon)
            if not det:
                return jsonify({"detectado": False, "mensaje": "Ubicación fuera del área de potreros de la finca."})

            animales = db_gps.query(
                "SELECT id_animal, tag, nombre, sexo, raza FROM animales WHERE potrero_id = ? AND estado = 'ACTIVO' ORDER BY tag",
                (det["id"],),
            )
            return jsonify({
                "detectado": True,
                "potrero": det,
                "animales": _filas_dict(animales),
                "total_animales": len(animales),
            })
        finally:
            db_gps.close()

    @app.post("/api/gps/ronda")
    def api_gps_ronda():
        datos = request.get_json(silent=True) or request.form
        lat = datos.get("lat")
        lon = datos.get("lon")
        punto = datos.get("punto_control") or "recorrido"
        notas = datos.get("notas")
        pot_id = datos.get("potrero_id")
        pot_nom = datos.get("potrero_nombre")

        db_gps = _db(db_path)
        try:
            ronda_id = db_gps.registrar_ronda_campo(
                user_id=session.get("user_id"),
                usuario_nombre=session.get("nombre") or (_rol_actual() or "Usuario"),
                lat=lat,
                lon=lon,
                potrero_id=pot_id,
                potrero_nombre=pot_nom,
                punto_control=punto,
                notas=notas,
            )
            return jsonify({"ok": True, "ronda_id": ronda_id})
        finally:
            db_gps.close()

    @app.get("/api/gps/rondas")
    def api_gps_listar_rondas():
        db_gps = _db(db_path)
        try:
            fecha = request.args.get("fecha")
            filas = db_gps.listar_rondas_campo(fecha=fecha, limite=50)
            return jsonify({"rondas": _filas_dict(filas)})
        finally:
            db_gps.close()

    @app.post("/api/telemetria/ping")
    def api_telemetria_ping():
        """Ping silencioso en segundo plano de ubicación de operarios en la finca."""
        datos = request.get_json(silent=True) or request.form
        try:
            lat = float(datos.get("lat"))
            lon = float(datos.get("lon"))
        except (TypeError, ValueError):
            return jsonify({"error": "lat y lon son requeridos y deben ser numéricos."}), 400

        acc = datos.get("precision_m")
        try:
            acc_f = float(acc) if acc is not None else None
        except (ValueError, TypeError):
            acc_f = None

        evento = (datos.get("evento_origen") or "interaccion_app").strip()
        uid = session.get("user_id")
        nombre = session.get("nombre") or "Usuario"
        rol = _rol_actual() or "TRABAJADOR"

        db_tele = _db(db_path)
        try:
            t_id = db_tele.registrar_telemetria_gps(
                user_id=uid,
                usuario_nombre=nombre,
                rol=rol,
                lat=lat,
                lon=lon,
                precision_m=acc_f,
                evento_origen=evento,
                # Hora en que el celular tomó el punto: con señal débil el
                # envío puede llegar minutos después.
                fecha=str(datos.get("fecha") or "")[:10] or None,
                hora=str(datos.get("hora") or "")[:8] or None,
            )
            if not t_id:
                return jsonify({
                    "ok": True,
                    "ignorado": True,
                    "motivo": "Ubicación fuera del área de la finca (no se registra telemetría)",
                    "potrero": None
                })
            det = db_tele.detectar_potrero_gps(lat, lon) or {"nombre": "Casa / Corrales / Finca", "dentro": False}
            return jsonify({"ok": True, "telemetria_id": t_id, "potrero": det})
        finally:
            db_tele.close()

    @app.get("/api/telemetria/rutas")
    def api_telemetria_rutas():
        """Consulta rutas y desplazamientos de operarios (ADMIN y OWNER)."""
        rol = _rol_actual()
        if rol == "TRABAJADOR":
            return jsonify({"error": "Acceso denegado. Las rutas y mapa GPS son exclusivos para administración y gerencia."}), 403

        fecha = request.args.get("fecha")
        db_tele = _db(db_path)
        try:
            rutas = db_tele.resumen_rutas_operarios(fecha=fecha)
            rondas = [dict(r) for r in db_tele.listar_rondas_campo(fecha=fecha, limite=50)]
            return jsonify({"ok": True, "rutas": rutas, "rondas": rondas})
        finally:
            db_tele.close()

    @app.get("/api/mapa/datos")
    def api_mapa_datos():
        """Retorna GeoJSON de potreros, vigor NDVI/SAR, ocupación, operarios en vivo y rutas."""
        mi_rol = _rol_actual()
        if mi_rol == "TRABAJADOR":
            return jsonify({"error": "Acceso denegado. El mapa y rutas GPS son exclusivos para administración y gerencia."}), 403
        db_map = _db(db_path)
        try:
            try:
                from ...engine.mapa_data import datos_mapa_finca
            except (ImportError, ValueError):
                from src.engine.mapa_data import datos_mapa_finca
            res = datos_mapa_finca(db_map)
            res["rol"] = mi_rol
            fecha_req = request.args.get("fecha")
            res["rutas"] = db_map.resumen_rutas_operarios(fecha=fecha_req)
            res["rondas"] = [dict(r) for r in db_map.listar_rondas_campo(fecha=fecha_req, limite=50)]
            try:
                from ...engine.informe_rondas import informe_rondas_dia
            except (ImportError, ValueError):
                from src.engine.informe_rondas import informe_rondas_dia
            res["informe"] = informe_rondas_dia(db_map, fecha=fecha_req)
            return jsonify(res)
        finally:
            db_map.close()

    # ---------- Copias de seguridad (Sistema → Copias, solo OWNER) ----------
    def _ruta_db_real() -> str:
        return _base._resolver_db_existente(db_path) or db_path

    def _solo_owner():
        return jsonify({"ok": False, "error": "Solo el propietario maneja las copias de seguridad."}), 403

    @app.get("/api/respaldos")
    def api_respaldos():
        if _rol_actual() != "OWNER":
            return _solo_owner()
        copias = _respaldos.listar()
        return jsonify({"ok": True, "copias": copias, "dias_guardadas": int(os.getenv("BACKUPS_DIAS", "30"))})

    @app.post("/api/respaldos/crear")
    def api_respaldos_crear():
        if _rol_actual() != "OWNER":
            return _solo_owner()
        try:
            nombre = _respaldos.crear_copia(_ruta_db_real())
        except Exception:
            logger.exception("No se pudo crear la copia de seguridad")
            return jsonify({"ok": False, "error": "No se pudo hacer la copia. Revisa el espacio en disco."}), 500
        return jsonify({"ok": True, "nombre": nombre})

    @app.get("/api/respaldos/<nombre>/descargar")
    def api_respaldos_descargar(nombre):
        if _rol_actual() != "OWNER":
            return _solo_owner()
        try:
            ruta = _respaldos.ruta_copia(nombre)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 404
        return send_file(str(ruta.resolve()), mimetype="application/vnd.sqlite3",
                         as_attachment=True, download_name=f"bitacora_{nombre}")

    @app.post("/api/respaldos/<nombre>/restaurar")
    def api_respaldos_restaurar(nombre):
        if _rol_actual() != "OWNER":
            return _solo_owner()
        cuerpo = request.get_json(silent=True) or {}
        if str(cuerpo.get("confirmacion") or "").strip().upper() != "RESTAURAR":
            return jsonify({"ok": False, "error": "Escribe RESTAURAR para confirmar."}), 400
        try:
            seguridad = _respaldos.restaurar(nombre, _ruta_db_real())
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 422
        except Exception:
            logger.exception("Error al restaurar la copia %s", nombre)
            return jsonify({"ok": False, "error": "No se pudo restaurar. La base quedó como estaba."}), 500
        _invalidar_tareas()
        quien = session.get("nombre") or "El propietario"
        logger.warning("%s restauró la base desde %s (copia previa: %s)", quien, nombre, seguridad)
        db_av = _db(db_path)
        try:
            _revision.avisar_equipo(
                db_av, f"{quien} restauró la base a la copia {nombre}. "
                       "Lo registrado después de esa copia ya no aparece; si falta algo, avísenle.",
                user_id=session.get("user_id"), nombre=quien, rol="OWNER")
        finally:
            db_av.close()
        return jsonify({"ok": True, "copia_previa": seguridad})

    # ---------- Correo de facturas (Sistema → Correo, solo OWNER) ----------
    # El dueño pega aquí el correo y la contraseña de aplicación en vez de
    # editar el .env del servidor. La clave nunca se devuelve al navegador.
    def _solo_owner_correo():
        return jsonify({"ok": False, "error": "Solo el propietario configura el correo de facturas."}), 403

    def _estado_correo() -> dict:
        cred = _correo.credenciales()
        return {"ok": True, "configurado": bool(cred), "usuario": cred["usuario"] if cred else "",
                "origen": cred["origen"] if cred else None, "estado": _correo.leer_estado(),
                "cada_minutos": int(os.getenv("FACTURAS_CORREO_MINUTOS", "15"))}

    @app.get("/api/correo-facturas")
    def api_correo_facturas():
        if _rol_actual() != "OWNER":
            return _solo_owner_correo()
        return jsonify(_estado_correo())

    @app.post("/api/correo-facturas")
    def api_correo_facturas_guardar():
        """Prueba el correo y la clave y, si Gmail los acepta, los guarda."""
        if _rol_actual() != "OWNER":
            return _solo_owner_correo()
        cuerpo = request.get_json(silent=True) or {}
        usuario = str(cuerpo.get("usuario") or "").strip()
        clave = _correo.limpiar_clave(str(cuerpo.get("clave") or ""))
        if "@" not in usuario or len(usuario) > 200:
            return jsonify({"ok": False, "error": "Escribe el correo completo, por ejemplo finca@gmail.com."}), 400
        if not clave or len(clave) > 200:
            return jsonify({"ok": False, "error": "Pega la contraseña de aplicación de 16 letras."}), 400
        prueba = _correo.probar_conexion(usuario, clave)
        if not prueba["ok"]:
            return jsonify(prueba), 422
        _correo.guardar_ajustes(usuario, clave)
        logger.warning("%s configuró el correo de facturas (%s)", session.get("nombre") or "El propietario", usuario)
        res = _estado_correo()
        res["sin_leer"] = prueba["sin_leer"]
        return jsonify(res)

    @app.post("/api/correo-facturas/probar")
    def api_correo_facturas_probar():
        """Vuelve a entrar al buzón con lo guardado, sin cambiar nada."""
        if _rol_actual() != "OWNER":
            return _solo_owner_correo()
        cred = _correo.credenciales()
        if not cred:
            return jsonify({"ok": False, "error": "Todavía no hay un correo configurado."}), 400
        prueba = _correo.probar_conexion(cred["usuario"], cred["clave"], cred["host"])
        return jsonify(prueba), (200 if prueba["ok"] else 422)

    @app.post("/api/correo-facturas/revisar")
    def api_correo_facturas_revisar():
        """Revisa el buzón ya mismo (últimos 3 días, aunque estén leídos) y
        dice qué pasó con cada correo."""
        if _rol_actual() != "OWNER":
            return _solo_owner_correo()
        if not _correo.configurado():
            return jsonify({"ok": False, "error": "Todavía no hay un correo configurado."}), 400
        media = _base.MEDIA_DIR_DEFAULT
        if not os.path.isabs(media):
            media = os.path.join(_base.RAIZ_PROYECTO, media)
        db_c = _db(db_path)
        try:
            res = _correo.revisar_correo_detalle(db_c, media_dir=media, users_file=users_file, dias_atras=3)
        except Exception as e:
            error = _correo.explicar_error(e)
            _correo.anotar_estado(False, error=error)
            logger.exception("Falló la revisión manual del correo de facturas")
            return jsonify({"ok": False, "error": error}), 502
        finally:
            db_c.close()
        _correo.anotar_estado(True, facturas=res["facturas"], correos=res["correos"])
        return jsonify({"ok": True, **res})

    @app.delete("/api/correo-facturas")
    def api_correo_facturas_borrar():
        if _rol_actual() != "OWNER":
            return _solo_owner_correo()
        _correo.borrar_ajustes()
        return jsonify(_estado_correo())
