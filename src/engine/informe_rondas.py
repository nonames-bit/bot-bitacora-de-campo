"""Informe diario de rondas por operario (Mapa → "Informe del día").

Sirve para supervisar si el personal sí recorrió los potreros con ganado.
Se arma solo con lo que ya se guarda:

- `telemetria_gps`: puntos que manda el celular mientras la app está abierta
  (al abrirla, cada 3 min, al registrar algo, con el mapa abierto).
- `rondas_campo`: "Guardar ronda aquí" del botón GPS de Registrar.
- `conteos_potrero`: "Guardar conteo" de Contar por potrero.

Límite que el informe dice en pantalla: con la app cerrada el celular no
manda nada, así que un hueco largo es "sin datos", no "no trabajó".
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

from ..db.database import SQL_GPS_PRECISO, Database, potreros_estables_por_punto
from ..utils import iso

# Hasta este hueco entre dos puntos se asume que siguió en el mismo potrero
# (los latidos llegan cada 3 min; se da margen por señal). Más es "sin datos".
HUECO_MAX_MIN = 10
# A esta distancia o menos del lindero cuenta como visita al potrero; "Cerca
# a X (Instalaciones)" puede estar a cientos de metros y no es visita.
DIST_VISITA_M = 30.0


def _seg(hora: Optional[str]) -> Optional[int]:
    try:
        t = datetime.strptime(str(hora)[:8], "%H:%M:%S")
    except (TypeError, ValueError):
        try:
            t = datetime.strptime(str(hora)[:5], "%H:%M")
        except (TypeError, ValueError):
            return None
    return t.hour * 3600 + t.minute * 60 + t.second


def _potreros_con_ganado(db: Database) -> dict[int, dict[str, Any]]:
    """Potreros reales (con lindero) con animales ACTIVO hoy."""
    from .mapa_data import _animales_por_potrero_vigente

    conteo, _ = _animales_por_potrero_vigente(db)
    filas = db.query("SELECT id, nombre FROM potreros WHERE geom_wkt_4326 IS NOT NULL")
    return {
        int(f["id"]): {"id": int(f["id"]), "nombre": f["nombre"], "animales": conteo[int(f["id"])]}
        for f in filas if conteo.get(int(f["id"]), 0) > 0
    }


def _resumen_persona(pts: list[dict]) -> dict[str, Any]:
    dueno = potreros_estables_por_punto(pts)
    tiempo: dict[Any, dict[str, Any]] = {}
    huecos: list[dict[str, str]] = []
    for k, pt in enumerate(pts):
        base = pts[dueno[k]]
        pid = base.get("potrero_id")
        nom = base.get("potrero_nombre") or "Fuera de potreros"
        dist = base.get("distancia_m")
        es_visita = pid is not None and (dist is None or float(dist) <= DIST_VISITA_M)
        clave = pid if es_visita else ("lugar", nom)
        reg = tiempo.setdefault(clave, {
            "potrero_id": pid if es_visita else None,
            "potrero": nom,
            "es_potrero": es_visita,
            "segundos": 0,
            "puntos": 0,
            "desde": pt.get("hora"),
            "hasta": pt.get("hora"),
        })
        reg["puntos"] += 1
        reg["hasta"] = pt.get("hora")
        if k + 1 < len(pts):
            a, b = _seg(pt.get("hora")), _seg(pts[k + 1].get("hora"))
            if a is not None and b is not None and b >= a:
                if (b - a) <= HUECO_MAX_MIN * 60:
                    reg["segundos"] += b - a
                else:
                    huecos.append({"desde": str(pt.get("hora"))[:5], "hasta": str(pts[k + 1].get("hora"))[:5],
                                   "minutos": (b - a) // 60})
    lugares = sorted(tiempo.values(), key=lambda r: (str(r["desde"])))
    for r in lugares:
        r["minutos"] = round(r.pop("segundos") / 60)
    return {
        "hora_inicio": pts[0].get("hora"),
        "hora_fin": pts[-1].get("hora"),
        "total_puntos": len(pts),
        "lugares": lugares,
        "potreros_visitados": sorted({r["potrero_id"] for r in lugares if r["es_potrero"]}),
        "huecos": huecos,
        "minutos_sin_datos": sum(h["minutos"] for h in huecos),
    }


def informe_rondas_dia(db: Database, fecha: Optional[str] = None) -> dict[str, Any]:
    f_iso = iso(fecha) if fecha else date.today().isoformat()
    filas = db.query(
        "SELECT user_id, usuario_nombre, rol, hora, lat, lon, precision_m, potrero_id, "
        "potrero_nombre, distancia_m FROM telemetria_gps WHERE fecha = ? AND " + SQL_GPS_PRECISO
        + " ORDER BY hora ASC, id ASC",
        (f_iso,),
    )
    por_user: dict[Any, list[dict]] = {}
    for f in filas:
        d = dict(f)
        por_user.setdefault(d.get("user_id") or d.get("usuario_nombre") or "?", []).append(d)

    rondas = db.query(
        "SELECT user_id, usuario_nombre, hora, potrero_id, potrero_nombre FROM rondas_campo WHERE fecha = ? ORDER BY hora",
        (f_iso,),
    )
    conteos = db.query(
        "SELECT registrado_por, registrado_por_nombre, hora, potrero_id, potrero_nombre, total, vistos "
        "FROM conteos_potrero WHERE fecha = ? ORDER BY hora",
        (f_iso,),
    )
    for r in rondas:
        por_user.setdefault(r["user_id"] or r["usuario_nombre"] or "?", [])
    for c in conteos:
        por_user.setdefault(c["registrado_por"] or c["registrado_por_nombre"] or "?", [])

    con_ganado = _potreros_con_ganado(db)
    personas = []
    visitados_equipo: set[int] = set()
    for uid, pts in por_user.items():
        mis_rondas = [dict(r) for r in rondas if (r["user_id"] or r["usuario_nombre"]) == uid]
        mis_conteos = [dict(c) for c in conteos if (c["registrado_por"] or c["registrado_por_nombre"]) == uid]
        nombre = (pts and pts[0].get("usuario_nombre")) or (mis_rondas and mis_rondas[0].get("usuario_nombre")) \
            or (mis_conteos and mis_conteos[0].get("registrado_por_nombre")) or f"Usuario {uid}"
        res = _resumen_persona(pts) if pts else {
            "hora_inicio": None, "hora_fin": None, "total_puntos": 0, "lugares": [],
            "potreros_visitados": [], "huecos": [], "minutos_sin_datos": 0,
        }
        visitados = set(res["potreros_visitados"])
        visitados |= {int(r["potrero_id"]) for r in mis_rondas if r.get("potrero_id")}
        visitados |= {int(c["potrero_id"]) for c in mis_conteos if c.get("potrero_id")}
        visitados_equipo |= visitados
        res.update({
            "user_id": uid,
            "nombre": nombre,
            "rol": (pts and pts[0].get("rol")) or "",
            "rondas": mis_rondas,
            "conteos": mis_conteos,
            "potreros_con_ganado_visitados": len(visitados & set(con_ganado)),
        })
        personas.append(res)

    orden_rol = {"TRABAJADOR": 0, "ADMIN": 1, "OWNER": 2}
    personas.sort(key=lambda p: (orden_rol.get(str(p["rol"]).upper(), 0), str(p["nombre"])))
    sin_visita = sorted((p for pid, p in con_ganado.items() if pid not in visitados_equipo),
                        key=lambda p: -p["animales"])
    return {
        "fecha": f_iso,
        "personas": personas,
        "potreros_con_ganado": len(con_ganado),
        "potreros_con_ganado_sin_visita": sin_visita,
        "hueco_max_min": HUECO_MAX_MIN,
    }
