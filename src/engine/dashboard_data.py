"""Datos de lectura del Dashboard PWA (WS-2).

Funciones puras que reciben ``db`` (instancia Database) como primer
parámetro y devuelven la MISMA forma de datos que produce ``src/pwa/app.py``.
SQL movido tal cual desde pwa/app.py (con sus comentarios). Cada sección SQL
está envuelta en su propio try/except: si falla, se loguea con
``logger.error(..., exc_info=True)`` y se acumula en ``errores`` en vez de
devolver un "falso 0/empty" silencioso.

Solo puede importar de ``src.db.database``, ``src.utils`` y stdlib.
NO importa pwa.app ni charts (evita ciclos).
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, timedelta
import re
from typing import Any, Optional

try:
    from ..db.database import (
        POTRERO_ACTUAL_EXPR,
        POTRERO_VIGENTE_SUBQUERY,
        SIN_POTRERO_LABEL,
        SQL_PARTO_REAL,
        SQL_POTRERO_REAL,
        ULT_TRASLADO_CTE,
        Database,
        potreros_reales_where,
    )
    from .reproductive_engine import (
        GESTACION_DIAS,
        calcular_indice_fertilidad,
        tramo_dias_abiertos,
        tramo_iep,
        tramo_del,
    )
    from .growth_engine import DIA_AJUSTE_DESTETE, peso_ajustado_destete
    from .genetic_engine import calcular_resumen_genetico_hato, nombre_raza_sg
    from .finanzas_categorias import CATEGORIAS_EGRESO, CATEGORIAS_INGRESO
    from .costeo_real import REF_PAJUELA, REF_SERVICIO_MONTA, gastos_del_animal, tarifas_reales
except ImportError:  # ejecución directa
    from src.db.database import (  # type: ignore
        POTRERO_ACTUAL_EXPR,
        POTRERO_VIGENTE_SUBQUERY,
        SIN_POTRERO_LABEL,
        SQL_PARTO_REAL,
        SQL_POTRERO_REAL,
        ULT_TRASLADO_CTE,
        Database,
        potreros_reales_where,
    )
    from src.engine.reproductive_engine import (  # type: ignore
        GESTACION_DIAS,
        calcular_indice_fertilidad,
        tramo_dias_abiertos,
        tramo_iep,
        tramo_del,
    )
    from src.engine.growth_engine import DIA_AJUSTE_DESTETE, peso_ajustado_destete  # type: ignore
    from src.engine.genetic_engine import calcular_resumen_genetico_hato, nombre_raza_sg  # type: ignore
    from src.engine.finanzas_categorias import CATEGORIAS_EGRESO, CATEGORIAS_INGRESO  # type: ignore
    from src.engine.costeo_real import REF_PAJUELA, REF_SERVICIO_MONTA, gastos_del_animal, tarifas_reales  # type: ignore

logger = logging.getLogger(__name__)

MEDIA_DIR_DEFAULT = os.getenv("MEDIA_DIR", "media")

# ---------------------------------------------------------------------------
# Constantes del módulo Carne y gaps de Reproducción (reportes estilo
# Software Ganadero). Son reglas de negocio acordadas con el usuario;
# ajustar aquí si cambia el manejo zootécnico de la finca.
# ---------------------------------------------------------------------------
DIAS_SIN_PESAR = 60            # último pesaje con más de N días => "vencido"
EDAD_CRIA_DIAS = 240           # <8 meses: pesaje mensual
EDAD_LEVANTE_DIAS = 540        # 8-18 meses: pesaje bimensual
FREQ_PESAJE_CRIA_DIAS = 30     # frecuencia de pesaje para crías (<8 m)
FREQ_PESAJE_LEVANTE_DIAS = 60  # frecuencia para levantes (8-18 m)
FREQ_PESAJE_ADULTO_DIAS = 90   # frecuencia para adultos (>18 m)
PRUEBA_COMPORTAMIENTO_DIAS = 90    # rango default de la prueba (ranking GMD)
VENTANA_DESTETES_MESES = 12        # destetes del reporte "Destete/Índice"
DIAS_PROYECCION_CELO = 21          # ciclo estral bovino
LIMITE_EVENTOS_TABLERO = 50        # "Últimos eventos de la finca" en el Tablero
VENTANA_CELO_DIAS = 3              # ±3 días alrededor del celo proyectado
DIAS_TORO_EN_SERVICIO = 60         # toro con monta natural en últimos N días
TOLERANCIA_PARTO_FEP_DIAS = 15     # parto en [FEP-15, hoy] cubre la FEP
DIAS_ABIERTOS_MIN_SIN_PROGRAMAR = 60  # días abiertos mínimos para "sin programar"
DIAS_ENTORADA = 365                # primer parto en los últimos 12 meses
DIAS_SERVICIOS_REALIZADOS = 30     # ventana default del listado de servicios
DIAS_CELOS_RECIENTES = 60          # "Celos recientes" en Reproducción (~3 ciclos)

# Celos observados = celos anotados + servicios que delatan un celo: una
# monta natural (el toro solo monta a la vaca en celo) o una IA hecha sobre
# celo visto (regla AM-PM). La IATF NO cuenta: es a tiempo fijo, sin celo.
# Una misma vaca y fecha cuenta una sola vez (celo anotado + su monta).
# Columnas: vaca_id, fecha, am_pm, origen ('CELO' / 'MONTA' / 'IA'), toro.
SQL_CELOS_OBSERVADOS = """
    SELECT c.vaca_id AS vaca_id, SUBSTR(c.fecha, 1, 10) AS fecha, c.am_pm AS am_pm,
           'CELO' AS origen, '' AS toro
    FROM celos c
    WHERE c.fecha IS NOT NULL
    UNION ALL
    SELECT s.vaca_id, SUBSTR(s.fecha, 1, 10), '',
           CASE WHEN UPPER(COALESCE(s.tipo_servicio, '')) IN ('MONTA', 'MN', 'MONTA_NATURAL')
                THEN 'MONTA' ELSE 'IA' END,
           COALESCE(s.toro_pajilla, '')
    FROM servicios s
    WHERE s.fecha IS NOT NULL
      AND UPPER(COALESCE(s.tipo_servicio, '')) != 'IATF'
      AND NOT EXISTS (SELECT 1 FROM celos c2
                      WHERE c2.vaca_id = s.vaca_id
                        AND SUBSTR(c2.fecha, 1, 10) = SUBSTR(s.fecha, 1, 10))
      AND NOT EXISTS (SELECT 1 FROM servicios s2
                      WHERE s2.vaca_id = s.vaca_id
                        AND SUBSTR(s2.fecha, 1, 10) = SUBSTR(s.fecha, 1, 10)
                        AND UPPER(COALESCE(s2.tipo_servicio, '')) != 'IATF'
                        AND s2.id < s.id)
"""

# Resumen reproductivo por vientre ACTIVO: una sola consulta correlacionada
# alimenta "debían haber parido", "sin programar", "proyección de celos" y
# "novillas entoradas" (evita 4 barridos casi idénticos sobre las mismas tablas).
SQL_VIENTRES_ACTIVOS = """
    SELECT a.id_animal, a.tag, a.nombre, a.fecha_nacimiento,
           (SELECT MAX(p.fecha) FROM partos p WHERE p.vaca_id = a.id_animal
              AND (p.tipo_evento IS NULL OR p.tipo_evento NOT IN ('ABORTO', 'REABSORCION'))) AS ult_parto,
           (SELECT MIN(p2.fecha) FROM partos p2 WHERE p2.vaca_id = a.id_animal
              AND (p2.tipo_evento IS NULL OR p2.tipo_evento NOT IN ('ABORTO', 'REABSORCION'))) AS primer_parto,
           (SELECT COUNT(*) FROM partos p3 WHERE p3.vaca_id = a.id_animal
              AND (p3.tipo_evento IS NULL OR p3.tipo_evento NOT IN ('ABORTO', 'REABSORCION'))) AS n_partos,
           (SELECT dg.resultado FROM diagnosticos_gestacion dg WHERE dg.vaca_id = a.id_animal
              ORDER BY dg.fecha DESC, dg.id DESC LIMIT 1) AS ult_diag_res,
           (SELECT dg.fecha FROM diagnosticos_gestacion dg WHERE dg.vaca_id = a.id_animal
              ORDER BY dg.fecha DESC, dg.id DESC LIMIT 1) AS ult_diag_fecha,
           (SELECT dg.dias_gestacion FROM diagnosticos_gestacion dg WHERE dg.vaca_id = a.id_animal
              ORDER BY dg.fecha DESC, dg.id DESC LIMIT 1) AS ult_diag_dias,
           (SELECT s.fecha FROM servicios s WHERE s.vaca_id = a.id_animal
              ORDER BY s.fecha DESC, s.id DESC LIMIT 1) AS ult_serv_fecha,
           (SELECT s.fep_calculada FROM servicios s WHERE s.vaca_id = a.id_animal
              ORDER BY s.fecha DESC, s.id DESC LIMIT 1) AS ult_serv_fep,
           (SELECT s.toro_pajilla FROM servicios s WHERE s.vaca_id = a.id_animal
              ORDER BY s.fecha DESC, s.id DESC LIMIT 1) AS ult_serv_toro,
           (SELECT MAX(c.fecha) FROM celos c WHERE c.vaca_id = a.id_animal) AS ult_celo_fecha,
           EXISTS(SELECT 1 FROM alertas al WHERE al.animal_id = a.id_animal
                  AND al.tipo_alerta = 'INSEMINACION_PROGRAMADA' AND al.estado = 'PENDIENTE') AS tiene_prog_ia
    FROM animales a
    WHERE a.estado = 'ACTIVO' AND (a.sexo IS NULL OR LOWER(SUBSTR(a.sexo, 1, 1)) = 'h')
"""


def _estado_reproductivo_vigente(r) -> str:
    """Clasifica una hembra ACTIVA: ``PRENADA`` / ``EN_ESPERA`` / ``ABIERTA``.

    ``EN_ESPERA`` = servida sin diagnóstico posterior (no se puede afirmar
    preñada ni vacía). ``PRENADA`` = el último evento reproductivo es un
    diagnóstico positivo. ``ABIERTA`` = la última palabra es un diagnóstico
    no positivo, o no hay servicio reciente."""
    diag_res = str(r["ult_diag_res"] or "").upper()
    diag_f = to_date_safe(r["ult_diag_fecha"])
    serv_f = to_date_safe(r["ult_serv_fecha"])
    if diag_f and (serv_f is None or diag_f >= serv_f):
        if "PREÑADA" in diag_res or "POSITIV" in diag_res:
            return "PRENADA"
        return "ABIERTA"
    if serv_f is not None:
        return "EN_ESPERA"
    return "ABIERTA"


def _calcular_debieron_parir(vientres, hoy: date) -> list[dict]:
    """Vacas con FEP vencida sin parto ni diagnóstico negativo posterior."""
    out = []
    for r in vientres:
        serv_f = to_date_safe(r["ult_serv_fecha"])
        fep = to_date_safe(r["ult_serv_fep"])
        if not serv_f or not fep or fep >= hoy:
            continue
        diag_f = to_date_safe(r["ult_diag_fecha"])
        if diag_f and diag_f >= serv_f:
            res = str(r["ult_diag_res"] or "").upper()
            if "VAC" in res or "NEGATIV" in res:
                continue  # el diagnóstico posterior explica la FEP vencida
        ult_parto = to_date_safe(r["ult_parto"])
        if ult_parto and ult_parto >= fep - timedelta(days=TOLERANCIA_PARTO_FEP_DIAS):
            continue  # ya parió dentro de la tolerancia
        out.append({
            "tag": r["tag"], "nombre": r["nombre"],
            "fecha_servicio": r["ult_serv_fecha"], "toro_pajilla": r["ult_serv_toro"],
            "fep_calculada": r["ult_serv_fep"],
            "dias_atraso": (hoy - fep).days,
        })
    out.sort(key=lambda x: x["dias_atraso"], reverse=True)
    return out


def _calcular_sin_programar(vientres, hoy: date) -> list[dict]:
    """Vacas paridas, abiertas >60d, sin IA programada ni servicio reciente."""
    out = []
    for r in vientres:
        ult_parto = to_date_safe(r["ult_parto"])
        if not ult_parto:
            continue  # sin parto no entra al rodeo de vientres a programar
        dias_abiertos = (hoy - ult_parto).days
        if dias_abiertos <= DIAS_ABIERTOS_MIN_SIN_PROGRAMAR:
            continue
        if _estado_reproductivo_vigente(r) != "ABIERTA":
            continue  # preñada o en espera de diagnóstico
        if r["tiene_prog_ia"]:
            continue
        serv_f = to_date_safe(r["ult_serv_fecha"])
        if serv_f and (hoy - serv_f).days <= DIAS_PROYECCION_CELO:
            continue  # servicio muy reciente
        out.append({
            "tag": r["tag"], "nombre": r["nombre"],
            "ultimo_parto": r["ult_parto"], "dias_abiertos": dias_abiertos,
        })
    out.sort(key=lambda x: x["dias_abiertos"], reverse=True)
    return out


def _calcular_proyeccion_celos(vientres, hoy: date) -> list[dict]:
    """Próximo celo esperado (+21d) de vacas no preñadas, próximos 30 días."""
    out = []
    for r in vientres:
        if _estado_reproductivo_vigente(r) == "PRENADA":
            continue
        ult_celo = to_date_safe(r["ult_celo_fecha"])
        serv_f = to_date_safe(r["ult_serv_fecha"])
        diag_f = to_date_safe(r["ult_diag_fecha"])
        ref = None
        fuente = None
        if ult_celo:
            ref, fuente = ult_celo, "Celo"
        # Un servicio sin diagnóstico posterior sirve de referencia para el
        # retorno al celo (si vuelve, está vacía).
        if serv_f and (diag_f is None or diag_f < serv_f) and (ref is None or serv_f > ref):
            ref, fuente = serv_f, "Servicio"
        if not ref:
            continue
        prox = ref + timedelta(days=DIAS_PROYECCION_CELO)
        ini = prox - timedelta(days=VENTANA_CELO_DIAS)
        fin = prox + timedelta(days=VENTANA_CELO_DIAS)
        if fin < hoy or ini > hoy + timedelta(days=30):
            continue
        out.append({
            "tag": r["tag"], "nombre": r["nombre"], "fuente": fuente,
            "fecha_base": ref.isoformat(), "proximo_celo": prox.isoformat(),
            "ventana_inicio": ini.isoformat(), "ventana_fin": fin.isoformat(),
            "en_dias": (prox - hoy).days,
        })
    out.sort(key=lambda x: x["proximo_celo"])
    return out


EDAD_PRIMER_PARTO_MESES = (15, 42)


def _calcular_novillas_entoradas(vientres, hoy: date) -> list[dict]:
    """Primerizas con primer parto en los últimos 12 meses."""
    lim = hoy - timedelta(days=DIAS_ENTORADA)
    etiquetas = {"PRENADA": "Preñada", "EN_ESPERA": "En espera", "ABIERTA": "Abierta"}
    out = []
    for r in vientres:
        primer = to_date_safe(r["primer_parto"])
        if not primer or primer < lim:
            continue
        fnac = to_date_safe(r["fecha_nacimiento"])
        edad_pp = round((primer - fnac).days / 30.44, 1) if fnac else None
        # Primer parto REGISTRADO no siempre es el primero real: una vaca de
        # 6 años con historia incompleta no es primeriza (y < 15 meses es un
        # error de registro). Solo edades realistas de primer parto.
        if edad_pp is not None and not (EDAD_PRIMER_PARTO_MESES[0] <= edad_pp <= EDAD_PRIMER_PARTO_MESES[1]):
            continue
        estado = _estado_reproductivo_vigente(r)
        out.append({
            "tag": r["tag"], "nombre": r["nombre"],
            "primer_parto": primer.isoformat(),
            "edad_primer_parto_meses": edad_pp,
            "estado_reproductivo": etiquetas.get(estado, estado),
        })
    out.sort(key=lambda x: x["primer_parto"], reverse=True)
    return out


# Evaluación de palpadores: un diagnóstico se comprueba con lo que pasó después.
_PALP_VENTANA_DIAS = 730        # diagnósticos de los últimos 2 años
_PALP_PARTO_MAX_POSITIVO = 270  # preñada hoy => pare antes de 270 días
_PALP_PARTO_MAX_NEGATIVO = 240  # vacía hoy pero parió antes de 240 días => ya tenía 43+ días de preñez
_PALP_CONTRADICE_DIAS = 150     # vacía o nuevo servicio tras un positivo, sin parto ni aborto en medio


def _es_positivo(res: Optional[str]) -> bool:
    r = (res or "").upper()
    return "PREÑ" in r or "PREN" in r or "POSITIV" in r or "GESTANTE" in r


def _es_negativo(res: Optional[str]) -> bool:
    r = (res or "").upper()
    return "VAC" in r or "NEGATIV" in r or "ABIERTA" in r


def _evaluacion_palpadores(db: Database, hoy: date) -> list[dict]:
    """Diagnósticos de los últimos 2 años por quien palpó o hizo la eco, y
    cuántos se comprobaron con lo que pasó después:

    - Preñada bien dicha: la vaca parió antes de 270 días.
    - Preñada mal dicha (error o pérdida): otra palpación la dio vacía, o la
      volvieron a servir, antes de 150 días y sin parto ni aborto en medio.
    - Vacía mal dicha: la vaca parió antes de 240 días (ya tenía 43 días o más
      de preñez cuando la palparon).
    - Vacía bien dicha: pasaron 240 días sin ese parto y la vaca sigue en la
      finca, o hay registros de ella después.
    Lo que todavía no se puede saber queda como "por comprobar"."""
    desde = (hoy - timedelta(days=_PALP_VENTANA_DIAS)).isoformat()
    try:
        filas = _filas_dict(db.query(
            """SELECT TRIM(COALESCE(d.responsable, '')) resp, d.vaca_id, d.fecha, d.resultado res,
                      a.tag, a.estado
               FROM diagnosticos_gestacion d JOIN animales a ON a.id_animal = d.vaca_id
               WHERE d.fecha >= ? ORDER BY d.vaca_id, d.fecha, d.id""", (desde,)))
        vacas = sorted({r["vaca_id"] for r in filas})
        partos: dict = {}
        cortes: dict = {}   # parto, aborto o pérdida: termina la gestación
        servicios: dict = {}
        diags: dict = {}
        if vacas:
            marcas = ",".join("?" * len(vacas))
            for p in db.query(f"SELECT vaca_id, fecha, {SQL_PARTO_REAL} AS es_real FROM partos "
                              f"WHERE vaca_id IN ({marcas}) AND (id_cria IS NULL OR id_cria != vaca_id)", vacas):
                d = to_date_safe(p["fecha"])
                if d:
                    cortes.setdefault(p["vaca_id"], []).append(d)
                    if p["es_real"]:
                        partos.setdefault(p["vaca_id"], []).append(d)
            for sv in db.query(f"SELECT vaca_id, fecha FROM servicios WHERE vaca_id IN ({marcas})", vacas):
                d = to_date_safe(sv["fecha"])
                if d:
                    servicios.setdefault(sv["vaca_id"], []).append(d)
            for dg in db.query(f"SELECT vaca_id, fecha, resultado FROM diagnosticos_gestacion "
                               f"WHERE vaca_id IN ({marcas})", vacas):
                d = to_date_safe(dg["fecha"])
                if d:
                    diags.setdefault(dg["vaca_id"], []).append((d, dg["resultado"]))
    except Exception:
        logger.error("evaluacion_palpadores fallo", exc_info=True)
        return []

    def _hay(lista, a: date, b: date) -> bool:
        return any(a < x <= b for x in lista)

    por: dict[str, dict] = {}
    for r in filas:
        f0 = to_date_safe(r["fecha"])
        positivo, negativo = _es_positivo(r["res"]), _es_negativo(r["res"])
        if not f0 or not (positivo or negativo):
            continue
        nombre = r["resp"] or "Sin anotar"
        e = por.setdefault(nombre.upper(), {
            "responsable": nombre, "palpaciones": 0, "prenadas": 0, "vacias": 0,
            "confirmadas": 0, "errores": 0, "contradichas": 0, "pendientes": 0,
            "sin_dato": not r["resp"], "lista_errores": []})
        e["palpaciones"] += 1
        vid = r["vaca_id"]
        pv, cv = partos.get(vid, []), cortes.get(vid, [])
        error = None
        bien = False
        if positivo:
            e["prenadas"] += 1
            lim = f0 + timedelta(days=_PALP_CONTRADICE_DIAS)
            for f1, res1 in sorted(diags.get(vid, [])):
                if f0 < f1 <= lim and _es_negativo(res1) and not _hay(cv, f0, f1):
                    error = f"Preñada, pero el {f1.isoformat()} la palparon vacía"
                    e["contradichas"] += 1
                    break
            if not error:
                for f1 in sorted(servicios.get(vid, [])):
                    if f0 < f1 <= lim and not _hay(cv, f0, f1):
                        error = f"Preñada, pero la volvieron a servir el {f1.isoformat()}"
                        break
            bien = not error and _hay(pv, f0, f0 + timedelta(days=_PALP_PARTO_MAX_POSITIVO))
            listo = (hoy - f0).days > _PALP_PARTO_MAX_POSITIVO
        else:
            e["vacias"] += 1
            lim = f0 + timedelta(days=_PALP_PARTO_MAX_NEGATIVO)
            parto = next((p for p in sorted(pv) if f0 < p <= lim), None)
            if parto:
                error = f"Vacía, pero parió el {parto.isoformat()} ({(parto - f0).days} días después)"
            listo = (hoy - f0).days > _PALP_PARTO_MAX_NEGATIVO
            if not error and listo:
                despues = [x for x in pv + servicios.get(vid, []) + [d for d, _ in diags.get(vid, [])] if x > lim]
                bien = (r["estado"] or "").upper() == "ACTIVO" or bool(despues)
        if error:
            e["errores"] += 1
            e["lista_errores"].append({"tag": r["tag"], "fecha": f0.isoformat(), "motivo": error})
        elif bien:
            e["confirmadas"] += 1
        elif not listo:
            e["pendientes"] += 1
    out = sorted(por.values(), key=lambda x: (x["sin_dato"], -x["palpaciones"]))
    for e in out:
        e["pct_prenez"] = round(e["prenadas"] / e["palpaciones"] * 100, 1) if e["palpaciones"] else 0.0
        comprobadas = e["confirmadas"] + e["errores"]
        e["comprobadas"] = comprobadas
        e["pct_acierto"] = round(e["confirmadas"] / comprobadas * 100, 1) if comprobadas else None
        e["semaforo"] = ("GRIS" if e["pct_acierto"] is None or comprobadas < 5 else
                         "VERDE" if e["pct_acierto"] >= 95 else "AMARILLO" if e["pct_acierto"] >= 90 else "ROJO")
        e["lista_errores"].sort(key=lambda x: x["fecha"], reverse=True)
    return out


def _usuarios_app() -> list[str]:
    """Nombres de los usuarios de la app (users.json)."""
    ruta = os.getenv("USERS_FILE") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server", "users.json")
    try:
        with open(ruta, encoding="utf-8") as f:
            datos = json.load(f)
    except (OSError, ValueError):
        return []
    return [str(u["nombre"]).strip() for u in datos
            if isinstance(u, dict) and str(u.get("nombre") or "").strip()]


def _responsable_valido(nombre: str) -> bool:
    """Descarta códigos importados de SG (01, 02...) y "Histórico SG":
    no dicen quién hizo el trabajo."""
    n = (nombre or "").strip()
    return bool(n) and not n.isdigit() and "HISTÓRICO" not in n.upper() and "HISTORICO" not in n.upper()


def _responsables_sugeridos(db: Database) -> list[str]:
    """Nombres para el campo '¿Quién palpa?' o '¿Quién lo hace?':
    usuarios del sistema activos primero (Jaime, Pipe, Sebas...),
    luego otros técnicos activos y responsables usados antes."""
    nombres: list[str] = [n for n in _usuarios_app() if _responsable_valido(n)]
    try:
        if hasattr(db, "sincronizar_usuarios_sistema"):
            db.sincronizar_usuarios_sistema()
        for q in (
            "SELECT nombre AS n FROM inseminadores WHERE COALESCE(activo, 1) = 1 AND es_usuario_sistema = 1 ORDER BY id ASC",
            "SELECT nombre AS n FROM inseminadores WHERE COALESCE(activo, 1) = 1 AND COALESCE(es_usuario_sistema, 0) = 0 ORDER BY nombre ASC",
            "SELECT DISTINCT TRIM(responsable) AS n FROM diagnosticos_gestacion "
            "WHERE responsable IS NOT NULL AND TRIM(responsable) != '' ORDER BY n LIMIT 30",
        ):
            for r in db.query(q):
                val = str(r["n"] or "").strip()
                if _responsable_valido(val) and val.upper() not in {x.upper() for x in nombres}:
                    nombres.append(val)
    except Exception:
        logger.error("responsables_sugeridos fallo", exc_info=True)
    return nombres


def _estados_lactancia(db: Database, hoy: Optional[date] = None) -> dict:
    try:
        from .lactancia import estados_lactancia
    except ImportError:  # ejecución directa
        from src.engine.lactancia import estados_lactancia  # type: ignore
    return estados_lactancia(db, hoy)


def _es_seca(estados: dict, animal_id: int, del_dias: int) -> bool:
    try:
        from .lactancia import es_seca
    except ImportError:  # ejecución directa
        from src.engine.lactancia import es_seca  # type: ignore
    return es_seca(estados, animal_id, del_dias)


def _contar_datos_revisar(db: Database) -> int:
    try:
        try:
            from .calidad_datos import revisar_datos
        except ImportError:  # ejecución directa
            from src.engine.calidad_datos import revisar_datos  # type: ignore
        return len(revisar_datos(db))
    except Exception:
        logger.error("contar datos_revisar fallo", exc_info=True)
        return 0


def datos_lista_trabajo(db: Database, hoy: Optional[date] = None, usar_cache: bool = False) -> dict:
    """Listas de trabajo del día (ver ``engine/tareas.py``)."""
    try:
        from .tareas import datos_tareas
    except ImportError:  # ejecución directa
        from src.engine.tareas import datos_tareas  # type: ignore
    out = datos_tareas(db, hoy, usar_cache=usar_cache)
    if not usar_cache:
        out["responsables_sugeridos"] = _responsables_sugeridos(db)
    return out


def _inventario_por_potrero_real(db: Database) -> list[dict]:
    """Inventario presente: solo potreros reales (geom WGS84), solo ACTIVOS,
    por potrero vigente (potrero_id y, si falta, último traslado: POTRERO_ACTUAL_EXPR). Añade "Sin potrero" solo si hay
    activos sin potrero vigente (NULL o legacy). Misma base que Pasturas."""
    try:
        cond_real = potreros_reales_where("p")
        filas = db.query(
            f"WITH {ULT_TRASLADO_CTE} "
            "SELECT p.id pid, COALESCE(p.nombre, p.codigo) potrero, COUNT(*) n "
            "FROM animales a "
            "LEFT JOIN ult_traslado ut ON ut.animal_id = a.id_animal AND ut.rn = 1 "
            f"JOIN potreros p ON p.id = {POTRERO_ACTUAL_EXPR} AND {cond_real} "
            "WHERE a.estado = 'ACTIVO' "
            "GROUP BY p.id ORDER BY n DESC, potrero ASC"
        )
        out = _filas_dict(filas)
        # Activos sin potrero vigente: vigente NULL o apunta a potrero
        # legacy/inexistente (los legacy nunca se listan como inventario).
        # Una sola consulta (sin N+1 por animal) con el mismo criterio.
        n_sin_val = 0
        try:
            cond_sin = potreros_reales_where("p")
            fila_sin = db.query_one(
                f"WITH {ULT_TRASLADO_CTE} "
                "SELECT COUNT(*) n FROM animales a "
                "LEFT JOIN ult_traslado ut ON ut.animal_id = a.id_animal AND ut.rn = 1 "
                f"LEFT JOIN potreros p ON p.id = {POTRERO_ACTUAL_EXPR} AND {cond_sin} "
                "WHERE a.estado = 'ACTIVO' AND p.id IS NULL"
            )
            n_sin_val = int(fila_sin["n"]) if fila_sin else 0
        except Exception:
            logger.error("seccion por_potrero sin_potrero fallo", exc_info=True)
            n_sin_val = 0
        if n_sin_val > 0:
            out.append({"potrero": SIN_POTRERO_LABEL, "n": n_sin_val})
        return out
    except Exception:
        logger.error("seccion por_potrero fallo", exc_info=True)
        return []


def _filas_dict(filas) -> list[dict]:
    return [dict(r) for r in (filas or [])]


# Feed de "Últimos eventos de la finca" (Tablero) y buscador de eventos.
# Tipos que se pueden filtrar desde la app: cada grupo junta los tipos
# de evento que el ganadero piensa como uno solo (p. ej. "Partos" = parto
# normal y gemelar).
GRUPOS_EVENTOS = {
    "PARTO": ("PARTO", "GEMELAR"),
    "PERDIDA": ("ABORTO", "REABSORCION", "MOMIFICACION", "MACERACION", "MUERTE_FETAL"),
    "MUERTE": ("MUERTE",),
    "VENTA": ("VENTA",),
    "COMPRA": ("COMPRA",),
    "DESCARTE": ("DESCARTE",),
    "TRASLADO": ("TRASLADO",),
    "DESTETE": ("DESTETE",),
    "SECADO": ("SECADO",),
    "PESAJE": ("PESAJE",),
    "TRATAMIENTO": ("TRATAMIENTO",),
    "SERVICIO": ("SERVICIO",),
    "PALPACION": ("DIAGNOSTICO",),
    "CELO": ("CELO",),
    "ORDENO": ("PAUSA_ORDENO", "REANUDAR_ORDENO"),
}

# Traslados de a uno (lo que lee el asistente y cuenta animal por animal).
_SQL_TRASLADOS_UNO = """SELECT 'TRASLADO' AS tipo, t.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   COALESCE(po.nombre, po.codigo, 'Origen') || ' ➔ ' || COALESCE(pd.nombre, pd.codigo, 'Destino') AS descripcion,
                   COALESCE(t.motivo, '') AS notas, t.id AS id
            FROM traslados t
            JOIN animales a ON a.id_animal = t.animal_id
            LEFT JOIN potreros po ON po.id = t.potrero_origen
            LEFT JOIN potreros pd ON pd.id = t.potrero_destino"""

# Traslados agrupados por lote (Tablero y buscador de eventos): los que se
# movieron el mismo día, del mismo potrero al mismo potrero, por la misma
# persona y con el mismo motivo salen en UN renglón. Ej. "mover todo el
# potrero" guarda un traslado por animal (92 renglones) y tapaba los demás
# eventos. Un renglón de lote lleva tag vacío, los aretes separados por
# espacio en detalle_tag (así el buscador por arete lo encuentra),
# detalle_label = 'LOTE:<n>' e id = el traslado más nuevo del lote (con él
# se ubica el lote para deshacerlo, ver Database.traslados_del_lote).
_SQL_TRASLADOS_LOTE = """SELECT 'TRASLADO' AS tipo, t.fecha AS fecha,
                   CASE WHEN COUNT(*) = 1 THEN MIN(a.tag) ELSE '' END AS tag,
                   CASE WHEN COUNT(*) = 1 THEN MIN(a.nombre) END AS nombre,
                   CASE WHEN COUNT(*) = 1 THEN '' ELSE GROUP_CONCAT(a.tag, ' ') END AS detalle_tag,
                   CASE WHEN COUNT(*) = 1 THEN '' ELSE 'LOTE:' || COUNT(*) END AS detalle_label,
                   COALESCE(MIN(po.nombre), MIN(po.codigo), 'Origen') || ' ➔ ' || COALESCE(MIN(pd.nombre), MIN(pd.codigo), 'Destino') AS descripcion,
                   COALESCE(t.motivo, '') AS notas, MAX(t.id) AS id
            FROM traslados t
            JOIN animales a ON a.id_animal = t.animal_id
            LEFT JOIN potreros po ON po.id = t.potrero_origen
            LEFT JOIN potreros pd ON pd.id = t.potrero_destino
            GROUP BY t.fecha, t.potrero_origen, t.potrero_destino,
                     COALESCE(CAST(t.registrado_por AS TEXT), ''), COALESCE(t.motivo, '')"""

_SQL_EVENTOS_UNION = """
            SELECT COALESCE(p.tipo_evento, 'PARTO') AS tipo,
                   p.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   COALESCE(c.tag, '') AS detalle_tag,
                   'Cría' AS detalle_label,
                   CASE COALESCE(p.tipo_evento, 'PARTO')
                       WHEN 'GEMELAR' THEN 'Parto gemelar'
                       WHEN 'ABORTO' THEN 'Aborto registrado'
                       WHEN 'REABSORCION' THEN 'Reabsorción embrionaria'
                       WHEN 'MOMIFICACION' THEN 'Momificación fetal'
                       WHEN 'MACERACION' THEN 'Maceración fetal'
                       WHEN 'MUERTE_FETAL' THEN 'Muerte fetal'
                       WHEN 'PARTO' THEN CASE WHEN p.sexo_cria IS NOT NULL THEN 'Cría ' || p.sexo_cria ELSE 'Parto registrado' END
                       ELSE 'Parto registrado'
                   END ||
                   CASE WHEN p.peso_nacimiento IS NOT NULL THEN ' (' || ROUND(p.peso_nacimiento, 1) || ' kg)' ELSE '' END AS descripcion,
                   COALESCE(p.notas, p.estado_cria, '') AS notas, p.id AS id
            FROM partos p
            JOIN animales a ON a.id_animal = p.vaca_id
            LEFT JOIN animales c ON c.id_animal = p.id_cria

            UNION ALL

            SELECT 'MUERTE' AS tipo, m.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   COALESCE(m.causa_presunta, 'Muerte registrada') AS descripcion,
                   COALESCE(m.notas, '') AS notas, m.id AS id
            FROM muertes m
            JOIN animales a ON a.id_animal = m.animal_id

            UNION ALL

            SELECT COALESCE(mo.tipo_movimiento, 'VENTA') AS tipo, mo.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   CASE
                       -- Si la cría se vendió en la misma fecha que su madre:
                       WHEN a.madre_id IS NOT NULL AND m_parent.tag IS NOT NULL AND EXISTS (
                           SELECT 1 FROM movimientos m_madre
                           WHERE m_madre.animal_id = a.madre_id
                             AND m_madre.fecha = mo.fecha
                             AND UPPER(m_madre.tipo_movimiento) = 'VENTA'
                       ) THEN m_parent.tag
                       -- Si la vaca se vendió con cría en la misma fecha (o cría lactante reciente):
                       ELSE COALESCE(
                           (SELECT c.tag FROM animales c
                            JOIN movimientos mc ON mc.animal_id = c.id_animal
                            WHERE c.madre_id = a.id_animal
                              AND mc.fecha = mo.fecha
                              AND UPPER(mc.tipo_movimiento) = 'VENTA'
                            LIMIT 1),
                           (SELECT c.tag FROM partos p
                            JOIN animales c ON c.id_animal = p.id_cria
                            WHERE p.vaca_id = a.id_animal
                              AND (julianday(mo.fecha) - julianday(p.fecha)) BETWEEN 0 AND 365
                            ORDER BY p.fecha DESC LIMIT 1),
                           ''
                       )
                   END AS detalle_tag,
                   CASE
                       WHEN a.madre_id IS NOT NULL AND m_parent.tag IS NOT NULL AND EXISTS (
                           SELECT 1 FROM movimientos m_madre
                           WHERE m_madre.animal_id = a.madre_id
                             AND m_madre.fecha = mo.fecha
                             AND UPPER(m_madre.tipo_movimiento) = 'VENTA'
                       ) THEN 'Madre'
                       WHEN (
                           EXISTS (
                               SELECT 1 FROM animales c
                               JOIN movimientos mc ON mc.animal_id = c.id_animal
                               WHERE c.madre_id = a.id_animal
                                 AND mc.fecha = mo.fecha
                                 AND UPPER(mc.tipo_movimiento) = 'VENTA'
                           )
                           OR EXISTS (
                               SELECT 1 FROM partos p
                               JOIN animales c ON c.id_animal = p.id_cria
                               WHERE p.vaca_id = a.id_animal
                                 AND (julianday(mo.fecha) - julianday(p.fecha)) BETWEEN 0 AND 365
                           )
                       ) THEN 'Cría'
                       ELSE ''
                   END AS detalle_label,
                   CASE
                       WHEN UPPER(COALESCE(mo.tipo_movimiento, 'VENTA')) = 'VENTA' THEN
                           CASE
                               WHEN a.madre_id IS NOT NULL AND m_parent.tag IS NOT NULL AND EXISTS (
                                   SELECT 1 FROM movimientos m_madre
                                   WHERE m_madre.animal_id = a.madre_id
                                     AND m_madre.fecha = mo.fecha
                                     AND UPPER(m_madre.tipo_movimiento) = 'VENTA'
                               ) THEN 'Venta (cría de ' || m_parent.tag || ')'
                               WHEN EXISTS (
                                   SELECT 1 FROM animales c
                                   JOIN movimientos mc ON mc.animal_id = c.id_animal
                                   WHERE c.madre_id = a.id_animal
                                     AND mc.fecha = mo.fecha
                                     AND UPPER(mc.tipo_movimiento) = 'VENTA'
                               ) THEN 'Venta con cría'
                               WHEN mo.procedencia_destino IS NOT NULL AND TRIM(mo.procedencia_destino) != '' THEN 'Venta a ' || TRIM(mo.procedencia_destino)
                               ELSE 'Venta registrada'
                           END
                       ELSE COALESCE(mo.procedencia_destino, 'Movimiento registrado')
                   END ||
                   CASE WHEN mo.precio IS NOT NULL AND mo.precio > 0 THEN ' · $' || ROUND(mo.precio, 0) ELSE '' END AS descripcion,
                   COALESCE(mo.notas, '') AS notas, mo.id AS id
            FROM movimientos mo
            JOIN animales a ON a.id_animal = mo.animal_id
            LEFT JOIN animales m_parent ON m_parent.id_animal = a.madre_id

            UNION ALL

            __TRASLADOS__

            UNION ALL

            SELECT 'DESTETE' AS tipo, de.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   'Destete' ||
                   CASE WHEN de.peso_kg IS NOT NULL THEN ' · ' || de.peso_kg || ' kg' ELSE '' END ||
                   CASE WHEN pd_cria.nombre IS NOT NULL OR pd_cria.codigo IS NOT NULL
                        THEN ' ➔ ' || COALESCE(pd_cria.nombre, pd_cria.codigo) ELSE '' END AS descripcion,
                   COALESCE(de.notas, '') AS notas, de.id AS id
            FROM destetes de
            JOIN animales a ON a.id_animal = de.animal_id
            LEFT JOIN potreros pd_cria ON pd_cria.id = de.potrero_cria

            UNION ALL

            SELECT 'SECADO' AS tipo, se.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   COALESCE(se.motivo, 'Secado registrado') ||
                   CASE WHEN pd_seca.nombre IS NOT NULL OR pd_seca.codigo IS NOT NULL
                        THEN ' ➔ ' || COALESCE(pd_seca.nombre, pd_seca.codigo) ELSE '' END AS descripcion,
                   COALESCE(se.notas, '') AS notas, se.id AS id
            FROM secados se
            JOIN animales a ON a.id_animal = se.animal_id
            LEFT JOIN potreros pd_seca ON pd_seca.id = se.potrero_destino

            UNION ALL

            SELECT 'PESAJE' AS tipo, pe.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   pe.peso_kg || ' kg' ||
                   CASE WHEN pe.gmd_calculada IS NOT NULL AND pe.gmd_calculada > 0
                        THEN ' (+' || ROUND(pe.gmd_calculada * 1000, 0) || ' g/d)'
                        ELSE '' END AS descripcion,
                   COALESCE(pe.evento, '') AS notas, pe.id AS id
            FROM pesajes pe
            JOIN animales a ON a.id_animal = pe.animal_id

            UNION ALL

            SELECT 'TRATAMIENTO' AS tipo, tr.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   tr.producto || CASE WHEN tr.dosis IS NOT NULL THEN ' ' || tr.dosis ELSE '' END AS descripcion,
                   COALESCE(tr.diagnostico, '') AS notas, tr.id AS id
            FROM tratamientos tr
            JOIN animales a ON a.id_animal = tr.animal_id

            UNION ALL

            SELECT 'SERVICIO' AS tipo, s.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   CASE 
                       WHEN UPPER(COALESCE(s.tipo_servicio, '')) IN ('MONTA', 'MN', 'MONTA_NATURAL') THEN 'Monta Natural'
                       WHEN UPPER(COALESCE(s.tipo_servicio, '')) = 'IATF' THEN 'IATF'
                       ELSE 'Inseminación (IA)'
                   END ||
                   CASE WHEN s.toro_pajilla IS NOT NULL AND TRIM(s.toro_pajilla) != '' THEN ' · ' || TRIM(s.toro_pajilla) ELSE '' END AS descripcion,
                   COALESCE(s.estado, '') AS notas, s.id AS id
            FROM servicios s
            JOIN animales a ON a.id_animal = s.vaca_id

            UNION ALL

            -- Palpaciones / ecografías (diagnóstico de gestación).
            SELECT 'DIAGNOSTICO' AS tipo, dg.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   CASE UPPER(COALESCE(dg.resultado, ''))
                       WHEN 'PREÑADA' THEN 'Preñada'
                       WHEN 'VACIA' THEN 'Vacía'
                       ELSE COALESCE(dg.resultado, 'Diagnóstico')
                   END ||
                   CASE WHEN dg.dias_gestacion IS NOT NULL AND dg.dias_gestacion > 0
                        THEN ' · ' || dg.dias_gestacion || ' días' ELSE '' END ||
                   CASE UPPER(COALESCE(dg.metodo, ''))
                       WHEN 'TACTO' THEN ' · Tacto'
                       WHEN 'ECOGRAFIA' THEN ' · Ecografía'
                       WHEN '' THEN ''
                       ELSE ' · ' || dg.metodo
                   END AS descripcion,
                   TRIM(
                       COALESCE(NULLIF(TRIM(COALESCE(dg.hallazgo, '')), ''), '') ||
                       CASE WHEN TRIM(COALESCE(dg.hallazgo, '')) != '' AND TRIM(COALESCE(dg.detalle, '')) != '' THEN ' · ' ELSE '' END ||
                       TRIM(COALESCE(dg.detalle, '')) ||
                       CASE WHEN TRIM(COALESCE(dg.responsable, '')) != ''
                            THEN CASE WHEN TRIM(COALESCE(dg.hallazgo, '')) || TRIM(COALESCE(dg.detalle, '')) != '' THEN ' · ' ELSE '' END
                                 || 'Palpó: ' || TRIM(dg.responsable)
                            ELSE '' END
                   ) AS notas, dg.id AS id
            FROM diagnosticos_gestacion dg
            JOIN animales a ON a.id_animal = dg.vaca_id

            UNION ALL

            SELECT 'CELO' AS tipo, ce.fecha AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   'Celo' || CASE WHEN TRIM(COALESCE(ce.am_pm, '')) != '' THEN ' ' || UPPER(TRIM(ce.am_pm)) ELSE '' END AS descripcion,
                   COALESCE(ce.notas, '') AS notas, ce.id AS id
            FROM celos ce
            JOIN animales a ON a.id_animal = ce.vaca_id
"""

# Feed adicional (opcional): pausas temporales de ordeño. Solo se
# agregan si la tabla ya existe (las bases viejas aún no la crearon),
# para no tumbar el feed completo del Tablero por una tabla faltante.
_SQL_EVENTOS_PAUSAS = """
            UNION ALL

            SELECT 'PAUSA_ORDENO' AS tipo, po.fecha_inicio AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   'Pausa de ordeño' ||
                   CASE WHEN po.motivo IS NOT NULL AND TRIM(po.motivo) != '' THEN ' · ' || TRIM(po.motivo) ELSE '' END AS descripcion,
                   COALESCE(po.notas, '') AS notas, po.id AS id
            FROM pausas_ordeno po
            JOIN animales a ON a.id_animal = po.animal_id

            UNION ALL

            SELECT 'REANUDAR_ORDENO' AS tipo, po.fecha_fin AS fecha, a.tag AS tag, a.nombre AS nombre,
                   '' AS detalle_tag,
                   '' AS detalle_label,
                   'Reanudación de ordeño' AS descripcion,
                   '' AS notas, po.id AS id
            FROM pausas_ordeno po
            JOIN animales a ON a.id_animal = po.animal_id
            WHERE po.fecha_fin IS NOT NULL
"""


def eventos_finca(
    db: Database,
    tipo: Optional[str] = None,
    q: Optional[str] = None,
    desde: Optional[str] = None,
    hasta: Optional[str] = None,
    limite: int = 50,
    offset: int = 0,
    agrupar_lotes: bool = False,
) -> list[dict]:
    """Eventos de campo (partos, muertes, ventas, traslados...) del más
    reciente al más viejo. Consulta histórica: incluye animales vendidos o
    muertos (no es inventario presente).

    ``tipo`` es una clave de ``GRUPOS_EVENTOS``; ``q`` busca en arete,
    nombre, cría/madre, detalle y notas; ``desde``/``hasta`` en ISO.
    ``agrupar_lotes`` junta en un renglón los traslados del mismo lote
    (ver _SQL_TRASLADOS_LOTE); sin él sale un renglón por animal.
    """
    traslados = _SQL_TRASLADOS_LOTE if agrupar_lotes else _SQL_TRASLADOS_UNO
    sql = "SELECT * FROM (" + _SQL_EVENTOS_UNION.replace("__TRASLADOS__", traslados)
    if db.query_one("SELECT 1 AS x FROM sqlite_master WHERE type = 'table' AND name = 'pausas_ordeno'") is not None:
        sql += _SQL_EVENTOS_PAUSAS
    sql += ")\nWHERE fecha IS NOT NULL AND TRIM(fecha) != ''"
    params: list = []
    tipos = GRUPOS_EVENTOS.get((tipo or "").strip().upper())
    if tipos:
        sql += " AND UPPER(tipo) IN (" + ",".join("?" * len(tipos)) + ")"
        params.extend(tipos)
    texto = (q or "").strip()
    if texto:
        patron = "%" + texto + "%"
        sql += (" AND (tag LIKE ? OR COALESCE(nombre, '') LIKE ? OR COALESCE(detalle_tag, '') LIKE ?"
                " OR COALESCE(descripcion, '') LIKE ? OR COALESCE(notas, '') LIKE ?)")
        params.extend([patron] * 5)
    if desde:
        sql += " AND substr(fecha, 1, 10) >= ?"
        params.append(desde[:10])
    if hasta:
        sql += " AND substr(fecha, 1, 10) <= ?"
        params.append(hasta[:10])
    limite = max(1, min(int(limite or 50), 500))
    offset = max(0, int(offset or 0))
    sql += " ORDER BY fecha DESC, id DESC LIMIT ? OFFSET ?"
    params.extend([limite, offset])
    return _filas_dict(db.query(sql, tuple(params)))


def _col(fila, columna: str):
    """Valor de una columna que puede no existir todavía (base sin migrar)."""
    try:
        return fila[columna]
    except (IndexError, KeyError):
        return None


def _ruta_relativa_media(ruta: str, media_dir: str = MEDIA_DIR_DEFAULT) -> str:
    """`fotos.ruta` en la BD ya incluye el prefijo del directorio de media
    (ej. `media/5953-2.jpg`, ver telegram_bot.py/dbf_importer.py) — esto lo
    recorta para no duplicarlo al armar la URL `/media/<rel>`."""
    r = str(ruta or "").replace("\\", "/").lstrip("/")
    prefijo = media_dir.replace("\\", "/").strip("/") + "/"
    if r.startswith(prefijo):
        return r[len(prefijo):]
    return os.path.basename(r)


def conteos_tablero(db: Database, potrero: Optional[str] = None) -> dict:
    """Tablero finca: activos por categoría, eventos 7d, retiros activos."""
    hoy = date.today()
    hace7 = (hoy - timedelta(days=7)).isoformat()
    hoy_iso = hoy.isoformat()
    errores: dict[str, str] = {}
    filtro_pot = ""
    params: tuple = ()
    if potrero:
        try:
            pid = db.potrero_id(potrero)
        except Exception as e:
            logger.error("seccion potrero_filtro fallo al resolver potrero", exc_info=True)
            errores["potrero_filtro"] = str(e)
            pid = None
        if pid is not None:
            # Filtro por potrero vigente (último traslado o potrero_id).
            filtro_pot = f" AND ({POTRERO_VIGENTE_SUBQUERY} = ?)"
            params = (pid,)
    base = f"FROM animales a WHERE a.estado = 'ACTIVO'{filtro_pot}"
    try:
        n = db.query_one(f"SELECT COUNT(*) n {base}", params)
        hem = db.query_one(f"SELECT COUNT(*) n {base} AND UPPER(a.sexo) LIKE 'H%'", params)
        mac = db.query_one(f"SELECT COUNT(*) n {base} AND UPPER(a.sexo) LIKE 'M%'", params)
        activos = int(n["n"]) if n else 0
        hembras = int(hem["n"]) if hem else 0
        machos = int(mac["n"]) if mac else 0
    except Exception as e:
        logger.error("seccion conteos_tablero fallo en conteos base", exc_info=True)
        errores["conteos"] = str(e)
        activos, hembras, machos = 0, 0, 0

    def _cnt(tabla: str, col: str = "vaca_id", fid: str = "id_animal") -> int:
        # Eventos 7d restringidos a animales ACTIVOS (y potrero si se filtra).
        r = db.query_one(
            f"SELECT COUNT(*) n FROM {tabla} e JOIN animales a ON a.id_animal = e.{col} "
            f"WHERE a.estado = 'ACTIVO' AND e.fecha >= ? AND e.fecha <= ?{filtro_pot}",
            (hace7, hoy_iso) + params,
        )
        return int(r["n"]) if r else 0

    try:
        partos_7d = _cnt("partos")
    except Exception as e:
        logger.error("seccion partos_7d fallo", exc_info=True)
        errores["partos_7d"] = str(e)
        partos_7d = 0
    try:
        r_celos = db.query_one(
            f"SELECT COUNT(*) n FROM ({SQL_CELOS_OBSERVADOS}) e JOIN animales a ON a.id_animal = e.vaca_id "
            f"WHERE a.estado = 'ACTIVO' AND e.fecha >= ? AND e.fecha <= ?{filtro_pot}",
            (hace7, hoy_iso) + params,
        )
        celos_7d = int(r_celos["n"]) if r_celos else 0
    except Exception as e:
        logger.error("seccion celos_7d fallo", exc_info=True)
        errores["celos_7d"] = str(e)
        celos_7d = 0
    try:
        servicios_7d = _cnt("servicios")
    except Exception as e:
        logger.error("seccion servicios_7d fallo", exc_info=True)
        errores["servicios_7d"] = str(e)
        servicios_7d = 0
    try:
        ret = db.query_one(
            """SELECT COUNT(DISTINCT t.animal_id) n FROM tratamientos t
               JOIN animales a ON a.id_animal = t.animal_id
               WHERE a.estado = 'ACTIVO'
               AND ((t.fecha_fin_retiro_leche IS NOT NULL AND t.fecha_fin_retiro_leche >= ?)
                OR (t.fecha_fin_retiro_carne IS NOT NULL AND t.fecha_fin_retiro_carne >= ?))""",
            (hoy_iso, hoy_iso),
        )
        retiros = int(ret["n"]) if ret else 0
    except Exception as e:
        logger.error("seccion retiros_activos fallo", exc_info=True)
        errores["retiros_activos"] = str(e)
        retiros = 0
    try:
        # Inventario presente: solo potreros reales, potrero vigente (traslados).
        por_potrero = _inventario_por_potrero_real(db)
    except Exception as e:
        logger.error("seccion por_potrero fallo", exc_info=True)
        errores["por_potrero"] = str(e)
        por_potrero = []

    try:
        eventos_recientes = eventos_finca(db, limite=LIMITE_EVENTOS_TABLERO, agrupar_lotes=True)
    except Exception as e:
        logger.error("seccion eventos_recientes fallo", exc_info=True)
        errores["eventos_recientes"] = str(e)
        eventos_recientes = []

    try:
        from .pronostico import obtener_pronostico_para_despacho
        _pron_hoy = obtener_pronostico_para_despacho(db, cache_ttl_horas=0.5)
        _dia_hoy = _pron_hoy["dias"][0] if _pron_hoy and _pron_hoy.get("dias") else None
        clima_hoy = None
        if _dia_hoy:
            _f = _dia_hoy.get("fecha")
            _curr = (_pron_hoy.get("current") or {}) if isinstance(_pron_hoy, dict) else {}
            clima_hoy = {
                "fecha": _f.isoformat() if hasattr(_f, "isoformat") else str(_f),
                "temp_max_c": _dia_hoy.get("temp_max_c"),
                "temp_min_c": _dia_hoy.get("temp_min_c"),
                "lluvia_mm": _dia_hoy.get("lluvia_mm"),
                "prob_lluvia_pct": _dia_hoy.get("prob_lluvia_pct"),
                "current": _curr,
                "esta_lloviendo": bool(_curr.get("esta_lloviendo", False)),
                "lluvia_actual_mm": _curr.get("lluvia_mm", 0.0),
            }
    except Exception as e:
        logger.error("seccion clima_hoy fallo", exc_info=True)
        errores["clima_hoy"] = str(e)
        clima_hoy = None

    tareas_asignadas: list[dict] = []
    tareas_realizadas_hoy: list[dict] = []
    try:
        rows_rec = db.query(
            """SELECT id, mensaje, fecha_programada, hora, estado, creado_por,
                      COALESCE(creado_por_nombre, '') AS creado_por_nombre,
                      asignado_a, asignado_a_id, tipo_objetivo, animal_tag, potrero_nombre,
                      tipo_tarea, prioridad, completado_en, completado_por,
                      notas_completado, foto_completado
               FROM recordatorios_programados
               WHERE estado = 'PENDIENTE'
               ORDER BY
                 CASE WHEN UPPER(COALESCE(prioridad, 'NORMAL')) = 'URGENTE' THEN 0 ELSE 1 END,
                 CASE WHEN fecha_programada IS NULL THEN 1 ELSE 0 END,
                 fecha_programada, hora, id LIMIT 30"""
        )
        for r in _filas_dict(rows_rec):
            fprog = str(r.get("fecha_programada") or "")[:10] or None
            try:
                faltan = (date.fromisoformat(fprog) - hoy).days if fprog else None
            except Exception:
                faltan = None
            tareas_asignadas.append({
                "id": r.get("id"),
                "mensaje": r.get("mensaje"),
                "fecha": fprog,
                "hora": r.get("hora"),
                "faltan_dias": faltan,
                "estado": r.get("estado") or "PENDIENTE",
                "creado_por": r.get("creado_por"),
                "creado_por_nombre": r.get("creado_por_nombre"),
                "asignado_a": r.get("asignado_a"),
                "asignado_a_id": r.get("asignado_a_id"),
                "tipo_objetivo": r.get("tipo_objetivo"),
                "animal_tag": r.get("animal_tag"),
                "potrero_nombre": r.get("potrero_nombre"),
                "tipo_tarea": r.get("tipo_tarea"),
                "prioridad": r.get("prioridad") or "NORMAL",
            })
    except Exception as e:
        logger.error("seccion tablero tareas_asignadas fallo", exc_info=True)
        errores["tareas_asignadas"] = str(e)

    try:
        rows_comp = db.query(
            """SELECT id, mensaje, fecha_programada, hora, estado, creado_por,
                      COALESCE(creado_por_nombre, '') AS creado_por_nombre,
                      asignado_a, asignado_a_id, tipo_objetivo, animal_tag, potrero_nombre,
                      tipo_tarea, prioridad, completado_en, completado_por,
                      notas_completado, foto_completado
               FROM recordatorios_programados
               WHERE estado IN ('REALIZADO', 'ENVIADO')
               ORDER BY COALESCE(completado_en, fecha_programada) DESC, id DESC LIMIT 15"""
        )
        for r in _filas_dict(rows_comp):
            tareas_realizadas_hoy.append({
                "id": r.get("id"),
                "mensaje": r.get("mensaje"),
                "fecha": str(r.get("fecha_programada") or "")[:10] or None,
                "hora": r.get("hora"),
                "estado": r.get("estado") or "REALIZADO",
                "creado_por": r.get("creado_por"),
                "creado_por_nombre": r.get("creado_por_nombre"),
                "asignado_a": r.get("asignado_a"),
                "asignado_a_id": r.get("asignado_a_id"),
                "tipo_objetivo": r.get("tipo_objetivo"),
                "animal_tag": r.get("animal_tag"),
                "potrero_nombre": r.get("potrero_nombre"),
                "tipo_tarea": r.get("tipo_tarea"),
                "prioridad": r.get("prioridad") or "NORMAL",
                "completado_en": r.get("completado_en"),
                "completado_por": r.get("completado_por"),
                "notas_completado": r.get("notas_completado"),
                "foto_completado": r.get("foto_completado"),
            })
    except Exception:
        pass

    out = {
        "activos": activos,
        "hembras": hembras,
        "machos": machos,
        "partos_7d": partos_7d,
        "celos_7d": celos_7d,
        "servicios_7d": servicios_7d,
        "retiros_activos": retiros,
        "tareas_conteos": (datos_lista_trabajo(db, hoy, usar_cache=True).get("conteos") or {}),
        "datos_revisar_n": _contar_datos_revisar(db),
        "por_potrero": por_potrero,
        "potrero_filtro": potrero,
        "eventos_recientes": eventos_recientes,
        "clima_hoy": clima_hoy,
        "tareas_asignadas": tareas_asignadas,
        "tareas_realizadas_hoy": tareas_realizadas_hoy,
    }
    if errores:
        out["errores"] = errores
    return out


def datos_reproduccion(db: Database, desde: Optional[str] = None, hasta: Optional[str] = None) -> dict:
    """Reproducción: FEP≤30d, eco d35 / palpación d60, celos AM-PM pendientes.

    ``desde``/``hasta`` acotan el listado "Servicios realizados" (default:
    últimos ``DIAS_SERVICIOS_REALIZADOS`` días); el resto de secciones no
    depende del rango."""
    hoy = date.today()
    hoy_iso_repro = hoy.isoformat()
    lim = (hoy + timedelta(days=30)).isoformat()
    errores: dict[str, str] = {}
    try:
        # "FEP ≤30d" = próximos partos, ventana hacia adelante desde hoy.
        # Faltaba el límite inferior: sin él, traía las 30 fechas MÁS
        # ANTIGUAS de toda la tabla (años atrás) en vez de las próximas.
        fep = _filas_dict(db.query(
            """SELECT a.tag, s.fecha, s.tipo_servicio, s.toro_pajilla, s.fep_calculada
               FROM servicios s JOIN animales a ON a.id_animal = s.vaca_id
               WHERE a.estado = 'ACTIVO' AND s.fep_calculada IS NOT NULL
               AND s.fep_calculada >= ? AND s.fep_calculada <= ?
               ORDER BY s.fep_calculada LIMIT 30""", (hoy_iso_repro, lim)))
    except Exception as e:
        logger.error("seccion fep_30d fallo", exc_info=True)
        errores["fep_30d"] = str(e)
        fep = []
    try:
        desde_celos = (hoy - timedelta(days=DIAS_CELOS_RECIENTES)).isoformat()
        celos = _filas_dict(db.query(
            f"""SELECT a.tag, co.fecha, co.am_pm, co.origen, co.toro
               FROM ({SQL_CELOS_OBSERVADOS}) co
               JOIN animales a ON a.id_animal = co.vaca_id
               WHERE a.estado = 'ACTIVO' AND co.fecha >= ? AND co.fecha <= ?
               ORDER BY co.fecha DESC LIMIT 30""", (desde_celos, hoy_iso_repro)))
    except Exception as e:
        logger.error("seccion celos_recientes fallo", exc_info=True)
        errores["celos_recientes"] = str(e)
        celos = []
    try:
        diags = _filas_dict(db.query(
            """SELECT a.tag, d.fecha, d.resultado, d.dias_gestacion, d.metodo, d.hallazgo, d.detalle, d.toro_pajuela, d.responsable
               FROM diagnosticos_gestacion d
               JOIN animales a ON a.id_animal = d.vaca_id
               WHERE a.estado = 'ACTIVO' ORDER BY d.fecha DESC LIMIT 20"""))
    except Exception as e:
        logger.error("seccion diagnosticos fallo", exc_info=True)
        errores["diagnosticos"] = str(e)
        diags = []
    try:
        pendientes = _filas_dict(db.query(
            "SELECT al.tipo_alerta, al.fecha_programada, al.descripcion FROM alertas al "
            "LEFT JOIN animales an ON an.id_animal = al.animal_id "
            "WHERE al.estado = 'PENDIENTE' AND al.tipo_alerta IN ('ECOGRAFIA','PALPACION') "
            "AND (al.animal_id IS NULL OR an.estado = 'ACTIVO') "
            "ORDER BY al.fecha_programada LIMIT 30"))
    except Exception as e:
        logger.error("seccion eco_palp_pendientes fallo", exc_info=True)
        errores["eco_palp_pendientes"] = str(e)
        pendientes = []
    try:
        cc_critica = _filas_dict(db.query(
            """SELECT a.tag, cc.fecha, cc.valor, cc.notas FROM condicion_corporal cc
               JOIN animales a ON a.id_animal = cc.animal_id
               WHERE a.estado = 'ACTIVO' AND cc.valor < 2.5
               ORDER BY cc.fecha DESC LIMIT 15"""
        ))
    except Exception as e:
        logger.error("seccion condicion_corporal_critica fallo", exc_info=True)
        errores["condicion_corporal_critica"] = str(e)
        cc_critica = []
    try:
        conc = db.kpis_reproductivos_concepcion()
    except Exception as e:
        logger.error("seccion kpis_concepcion fallo", exc_info=True)
        errores["kpis_concepcion"] = str(e)
        conc = None
    try:
        # Días abiertos de verdad: parto -> servicio que la preñó.
        dias_ab = db.dias_abiertos_concepcion(hoy=hoy)
    except Exception as e:
        logger.error("seccion dias_abiertos fallo", exc_info=True)
        errores["dias_abiertos"] = str(e)
        dias_ab = None
    try:
        # Aparte: vacas paridas que siguen sin servir, días desde el parto a hoy.
        dias_vacias = db.dias_abiertos_promedio_hato(hoy)
    except Exception as e:
        logger.error("seccion dias_vacias fallo", exc_info=True)
        errores["dias_vacias"] = str(e)
        dias_vacias = None
    try:
        iep = db.iep_promedio_hato()
    except Exception as e:
        logger.error("seccion iep fallo", exc_info=True)
        errores["iep"] = str(e)
        iep = None
    try:
        edad_1p = db.edad_primer_parto_promedio_meses()
    except Exception as e:
        logger.error("seccion edad_1er_parto fallo", exc_info=True)
        errores["edad_1er_parto"] = str(e)
        edad_1p = None

    # Métricas avanzadas Software Ganadero: I.F. y Distribución de Días Abiertos
    indice_fert = None
    dist_da = []
    try:
        sql_vientres = f"""
            SELECT a.id_animal, a.tag, a.fecha_nacimiento,
                   (SELECT MAX(p.fecha) FROM partos p WHERE p.vaca_id = a.id_animal AND {SQL_PARTO_REAL}) AS ult_parto,
                   (SELECT dg.resultado FROM diagnosticos_gestacion dg WHERE dg.vaca_id = a.id_animal ORDER BY dg.fecha DESC, dg.id DESC LIMIT 1) AS ult_diag_res,
                   (SELECT MAX(dg.fecha) FROM diagnosticos_gestacion dg WHERE dg.vaca_id = a.id_animal) AS ult_diag_fecha,
                   (SELECT MAX(s.fecha) FROM servicios s WHERE s.vaca_id = a.id_animal) AS ult_serv_fecha,
                   (SELECT MAX(c.fecha) FROM celos c WHERE c.vaca_id = a.id_animal) AS ult_celo_fecha,
                   (SELECT pt.nombre FROM potreros pt WHERE pt.id = {POTRERO_VIGENTE_SUBQUERY}) AS potrero
            FROM animales a
            WHERE a.estado = 'ACTIVO' AND (a.sexo IS NULL OR LOWER(SUBSTR(a.sexo, 1, 1)) = 'h')
        """
        vientres_filas = db.query(sql_vientres)
        total_prenadas = 0
        vacas_descanso = 0
        total_vientres = 0

        tramos_da_order = ["0-90", "91-120", "121-150", "151-180", "181-210", "211-240", "241-270", "271-300", ">300"]
        conteo_da = {t: 0 for t in tramos_da_order}
        # Las vacas de cada tramo, para poder tocarlo y ver cuáles son.
        animales_da: dict[str, list] = {t: [] for t in tramos_da_order}
        total_vacas_abiertas = 0

        for r in vientres_filas:
            fnac = r["fecha_nacimiento"]
            ult_p = r["ult_parto"]
            edad_dias = None
            if fnac and len(str(fnac)) >= 10:
                try:
                    edad_dias = (hoy - date.fromisoformat(str(fnac)[:10])).days
                except Exception:
                    edad_dias = None

            # Es vientre apto si ya parió o si tiene edad >= 3 años (1095 días)
            es_apta = bool(ult_p) or (edad_dias is not None and edad_dias >= 1095)
            if not es_apta:
                continue

            total_vientres += 1

            # Evaluar preñez
            res_diag = str(r["ult_diag_res"] or "").upper()
            esta_prenada = "PREÑADA" in res_diag or "POSITIV" in res_diag
            # Un diagnóstico de preñez anterior al último parto ya no vale:
            # esa preñez terminó en ese parto.
            f_diag = str(r["ult_diag_fecha"] or "")[:10]
            if esta_prenada and ult_p and f_diag and f_diag <= str(ult_p)[:10]:
                esta_prenada = False

            if esta_prenada:
                total_prenadas += 1
            else:
                if ult_p and len(str(ult_p)) >= 10:
                    try:
                        dias_p = (hoy - date.fromisoformat(str(ult_p)[:10])).days
                    except Exception:
                        dias_p = None
                    if dias_p is not None and dias_p >= 0:
                        if dias_p <= 120:
                            vacas_descanso += 1
                        tr = tramo_dias_abiertos(dias_p)
                        if tr in conteo_da:
                            conteo_da[tr] += 1
                            total_vacas_abiertas += 1
                            f_serv = str(r["ult_serv_fecha"] or "")[:10]
                            animales_da[tr].append({
                                "tag": r["tag"],
                                "dias": dias_p,
                                "ult_parto": str(ult_p)[:10],
                                # Servicio después del último parto (si no, "sin servir").
                                "ult_servicio": f_serv if f_serv and f_serv > str(ult_p)[:10] else None,
                                "potrero": r["potrero"] or SIN_POTRERO_LABEL,
                            })

        indice_fert = calcular_indice_fertilidad(total_prenadas, vacas_descanso, total_vientres)
        for t in tramos_da_order:
            cnt = conteo_da[t]
            pct = round((cnt / total_vacas_abiertas) * 100, 1) if total_vacas_abiertas > 0 else 0.0
            vacas_tramo = sorted(animales_da[t], key=lambda x: -x["dias"])
            dist_da.append({"tramo": t, "cantidad": cnt, "pct": pct, "animales": vacas_tramo})
    except Exception as e:
        logger.error("seccion indice_fertilidad_sg fallo", exc_info=True)
        errores["indice_fertilidad_sg"] = str(e)

    # Distribución de IEP por tramos (Software Ganadero)
    dist_iep = []
    try:
        iep_filas = db.intervalos_entre_partos_detalle()
        # Arete, estado y potrero de cada vaca (el IEP es historia: incluye
        # vacas vendidas o muertas; el potrero solo se muestra si sigue activa).
        info_vacas: dict = {}
        ids_vacas = sorted({f["vaca_id"] for f in iep_filas})
        for i in range(0, len(ids_vacas), 500):
            lote = ids_vacas[i:i + 500]
            marcas = ",".join("?" * len(lote))
            for r in db.query(
                f"""SELECT a.id_animal, a.tag, a.estado,
                           (SELECT pt.nombre FROM potreros pt WHERE pt.id = {POTRERO_VIGENTE_SUBQUERY}) AS potrero
                    FROM animales a WHERE a.id_animal IN ({marcas})""",
                tuple(lote),
            ):
                info_vacas[r["id_animal"]] = r
        tramos_iep_order = ["<365", "365-395", "396-425", "426-455", "456-485", ">485"]
        conteo_iep = {t: 0 for t in tramos_iep_order}
        animales_iep: dict[str, list] = {t: [] for t in tramos_iep_order}
        total_obs_iep = 0
        for f in iep_filas:
            dias = f["dias"]
            if dias and dias > 0:
                tr = tramo_iep(int(dias))
                if tr in conteo_iep:
                    conteo_iep[tr] += 1
                    total_obs_iep += 1
                    iv = info_vacas.get(f["vaca_id"])
                    if iv is None:
                        continue
                    activa = (iv["estado"] or "") == "ACTIVO"
                    animales_iep[tr].append({
                        "tag": iv["tag"],
                        "dias": int(dias),
                        "desde": f["desde"],
                        "hasta": f["hasta"],
                        "activa": activa,
                        "estado": iv["estado"] or "",
                        "potrero": (iv["potrero"] or SIN_POTRERO_LABEL) if activa else None,
                    })
        for t in tramos_iep_order:
            cnt = conteo_iep[t]
            pct = round((cnt / total_obs_iep) * 100, 1) if total_obs_iep > 0 else 0.0
            # Primero las que siguen en la finca, luego los partos más recientes.
            lista = sorted(animales_iep[t], key=lambda x: x["hasta"], reverse=True)
            lista.sort(key=lambda x: not x["activa"])
            dist_iep.append({"tramo": t, "cantidad": cnt, "pct": pct, "animales": lista,
                             "activas": sum(1 for x in lista if x["activa"])})
    except Exception as e:
        logger.error("seccion dist_iep fallo", exc_info=True)
        errores["dist_iep"] = str(e)

    kpis = {
        "iep_promedio_dias": iep["iep_promedio_dias"] if iep else None,
        "dias_abiertos_promedio": dias_ab["dias_abiertos_promedio"] if dias_ab else None,
        "dias_abiertos_n": dias_ab["n"] if dias_ab else 0,
        "dias_vacias_hoy_promedio": dias_vacias["dias_abiertos_promedio"] if dias_vacias else None,
        "dias_vacias_hoy_n": dias_vacias["n"] if dias_vacias else 0,
        "servicios_por_concepcion": conc["servicios_por_concepcion"] if conc else None,
        "tasa_concepcion": conc["tasa_concepcion"] if conc else None,
        "edad_primer_parto_meses": edad_1p["edad_primer_parto_meses"] if edad_1p else None,
        "indice_fertilidad_pct": indice_fert["indice_pct"] if indice_fert else None,
    }

    perdidas = None
    try:
        perdidas = db.metricas_perdidas_reproductivas()
    except Exception as e:
        logger.error("seccion perdidas_reproductivas fallo", exc_info=True)
        errores["perdidas_reproductivas"] = str(e)

    pajuelas_data = []
    pajuelas_inactivas_data = []
    termo_data = None
    alertas_paj = []
    try:
        pajuelas_data = _filas_dict(db.listar_pajuelas(solo_activas=True))
        pajuelas_inactivas_data = _filas_dict(db.listar_pajuelas_inactivas())
        termo_data = db.ultimo_estado_termo(hoy)
        alertas_paj = _filas_dict(db.alertas_stock_pajuelas(3))
    except Exception as e:
        logger.error("seccion pajuelas/termo fallo", exc_info=True)
        errores["pajuelas_termo"] = str(e)

    evaluacion_inseminadores = []
    try:
        evaluacion_inseminadores = db.evaluar_inseminadores(
            desde=(hoy - timedelta(days=_PALP_VENTANA_DIAS)).isoformat())
    except Exception as e:
        logger.error("seccion evaluacion_inseminadores fallo", exc_info=True)
        errores["evaluacion_inseminadores"] = str(e)

    iatf_data = {}
    try:
        iatf_data = {
            "lotes": db.listar_lotes_iatf(),
            "protocolos": db.listar_protocolos_iatf(),
            "metricas": db.evaluar_metricas_iatf(),
        }
    except Exception as e:
        logger.error("seccion iatf fallo", exc_info=True)
        errores["iatf"] = str(e)

    # --- Gaps estilo Software Ganadero (menú Reproducción) ---
    vientres: list[dict] = []
    try:
        vientres = _filas_dict(db.query(SQL_VIENTRES_ACTIVOS))
    except Exception as e:
        logger.error("seccion vientres_activos fallo", exc_info=True)
        errores["vientres_activos"] = str(e)

    try:
        debieron_parir = _calcular_debieron_parir(vientres, hoy)
    except Exception as e:
        logger.error("seccion debieron_parir fallo", exc_info=True)
        errores["debieron_parir"] = str(e)
        debieron_parir = []
    try:
        sin_programar = _calcular_sin_programar(vientres, hoy)
    except Exception as e:
        logger.error("seccion sin_programar fallo", exc_info=True)
        errores["sin_programar"] = str(e)
        sin_programar = []
    try:
        proyeccion_celos = _calcular_proyeccion_celos(vientres, hoy)
    except Exception as e:
        logger.error("seccion proyeccion_celos fallo", exc_info=True)
        errores["proyeccion_celos"] = str(e)
        proyeccion_celos = []
    try:
        novillas_entoradas = _calcular_novillas_entoradas(vientres, hoy)
    except Exception as e:
        logger.error("seccion novillas_entoradas fallo", exc_info=True)
        errores["novillas_entoradas"] = str(e)
        novillas_entoradas = []

    # Servicios realizados en la ventana pedida (default últimos 30 días).
    hasta_d = to_date_safe(hasta) or hoy
    desde_d = to_date_safe(desde) or (hasta_d - timedelta(days=DIAS_SERVICIOS_REALIZADOS))
    servicios_realizados = []
    try:
        servicios_realizados = _filas_dict(db.query(
            """SELECT s.fecha, a.tag, a.nombre, s.tipo_servicio, s.toro_pajilla, s.inseminador,
                      (SELECT dg.resultado FROM diagnosticos_gestacion dg
                        WHERE dg.vaca_id = s.vaca_id AND dg.fecha >= s.fecha
                        ORDER BY dg.fecha ASC, dg.id ASC LIMIT 1) AS resultado_diag
               FROM servicios s JOIN animales a ON a.id_animal = s.vaca_id
               WHERE a.estado = 'ACTIVO' AND s.fecha IS NOT NULL
                 AND s.fecha >= ? AND s.fecha <= ?
               ORDER BY s.fecha DESC, s.id DESC LIMIT 200""",
            (desde_d.isoformat(), hasta_d.isoformat())))
    except Exception as e:
        logger.error("seccion servicios_realizados fallo", exc_info=True)
        errores["servicios_realizados"] = str(e)

    # Reproductores en servicio / descanso (manual, monta o potrero con hembras).
    reproductores_estado = []
    try:
        try:
            from .tareas import estado_toros
        except ImportError:  # ejecución directa
            from src.engine.tareas import estado_toros  # type: ignore
        reproductores_estado = estado_toros(db, hoy)
    except Exception as e:
        logger.error("seccion reproductores_estado fallo", exc_info=True)
        errores["reproductores_estado"] = str(e)

    out: dict[str, Any] = {
        "fep_30d": fep,
        "celos_recientes": celos,
        "dias_celos_recientes": DIAS_CELOS_RECIENTES,
        "diagnosticos": diags,
        "eco_palp_pendientes": pendientes,
        "condicion_corporal_critica": cc_critica,
        "kpis": kpis,
        "indice_fertilidad": indice_fert,
        "distribucion_dias_abiertos": dist_da,
        "distribucion_iep": dist_iep,
        "perdidas": perdidas,
        "pajuelas": pajuelas_data,
        "pajuelas_inactivas": pajuelas_inactivas_data,
        "pajillas": pajuelas_data,
        "pajillas_inactivas": pajuelas_inactivas_data,
        "termo": termo_data,
        "alertas_pajuelas": alertas_paj,
        "alertas_pajillas": alertas_paj,
        "evaluacion_inseminadores": evaluacion_inseminadores,
        "iatf": iatf_data,
        "debieron_parir": debieron_parir,
        "sin_programar": sin_programar,
        "proyeccion_celos": proyeccion_celos,
        "servicios_realizados": servicios_realizados,
        "servicios_rango": {"desde": desde_d.isoformat(), "hasta": hasta_d.isoformat()},
        "novillas_entoradas": novillas_entoradas,
        "reproductores_estado": reproductores_estado,
        "lista_trabajo": datos_lista_trabajo(db, hoy),
        "evaluacion_palpadores": _evaluacion_palpadores(db, hoy),
        "responsables_sugeridos": _responsables_sugeridos(db),
    }
    if errores:
        out["errores"] = errores
    return out


def datos_carne(db: Database, desde: Optional[str] = None, hasta: Optional[str] = None) -> dict:
    """Reportes de carne estilo Software Ganadero (solo lectura, PWA).

    - ``sin_pesar``: nunca pesados vs. último pesaje con más de ``DIAS_SIN_PESAR``.
    - ``a_pesar_edad``: vencidos según su frecuencia por categoría etaria.
    - ``destetes`` / ``indice_productivo``: destetes de los últimos 12 meses
      con peso ajustado a 205d (``growth_engine``) e índice por vaca.
    - ``proyeccion_destetes``: FEP + 205d de vacas preñadas, resumen por mes.
    - ``prueba_comportamiento``: ranking GMD de machos en un rango de fechas.

    Regla Fundamental de Inventario: todo listado filtra ``estado='ACTIVO'``
    (el reporte histórico de destetes sí muestra la cría aunque ya no esté
    activa, porque es producción pasada, no inventario presente).
    """
    hoy = date.today()
    errores: dict[str, str] = {}

    # --- Base: ACTIVOS con último pesaje y potrero actual (alimenta 1 y 2) ---
    sin_pesar_nunca: list[dict] = []
    sin_pesar_vencidos: list[dict] = []
    a_pesar_edad: list[dict] = []
    sin_fecha_nacimiento_n = 0
    filas_pes: list[dict] = []
    try:
        filas_pes = _filas_dict(db.query(f"""
            WITH {ULT_TRASLADO_CTE}
            SELECT a.tag, a.nombre, a.sexo, a.fecha_nacimiento, a.potrero_id,
                   ut.potrero_destino,
                   (SELECT MAX(p.fecha) FROM pesajes p WHERE p.animal_id = a.id_animal) AS ult_pesaje,
                   pt.nombre AS potrero
            FROM animales a
            LEFT JOIN ult_traslado ut ON ut.animal_id = a.id_animal AND ut.rn = 1
            LEFT JOIN potreros pt ON pt.id = {POTRERO_ACTUAL_EXPR}
            WHERE a.estado = 'ACTIVO'
        """))
        for r in filas_pes:
            ult = to_date_safe(r["ult_pesaje"])
            dias_sin = (hoy - ult).days if ult else None
            fnac = to_date_safe(r["fecha_nacimiento"])
            edad_dias = (hoy - fnac).days if fnac else None
            base = {
                "tag": r["tag"], "nombre": r["nombre"],
                "sexo": r["sexo"], "potrero": r["potrero"] or SIN_POTRERO_LABEL,
                "ultimo_pesaje": r["ult_pesaje"], "dias_sin_pesar": dias_sin,
                "edad_dias": edad_dias,
            }
            if ult is None:
                sin_pesar_nunca.append(base)
            elif dias_sin is not None and dias_sin > DIAS_SIN_PESAR:
                sin_pesar_vencidos.append(base)
            # Sin fecha de nacimiento: frecuencia de adulto, para que no
            # desaparezca de la agenda de pesaje.
            if edad_dias is None:
                sin_fecha_nacimiento_n += 1
                freq, categoria = FREQ_PESAJE_ADULTO_DIAS, "SIN_EDAD"
            elif edad_dias < EDAD_CRIA_DIAS:
                freq, categoria = FREQ_PESAJE_CRIA_DIAS, "CRIA"
            elif edad_dias < EDAD_LEVANTE_DIAS:
                freq, categoria = FREQ_PESAJE_LEVANTE_DIAS, "LEVANTE"
            else:
                freq, categoria = FREQ_PESAJE_ADULTO_DIAS, "ADULTO"
            if ult is None or (dias_sin is not None and dias_sin > freq):
                a_pesar_edad.append({
                    **base, "frecuencia_dias": freq, "categoria": categoria,
                    "estado_pesaje": "NUNCA" if ult is None else "VENCIDO",
                    "dias_vencido": (dias_sin - freq) if ult else None,
                    "proximo_pesaje": (ult + timedelta(days=freq)).isoformat() if ult else None,
                })
        sin_pesar_vencidos.sort(key=lambda x: x["dias_sin_pesar"] or 0, reverse=True)
        a_pesar_edad.sort(key=lambda x: (x["frecuencia_dias"], x["edad_dias"] is None, -(x["edad_dias"] or 0)))
    except Exception as e:
        logger.error("datos_carne seccion sin_pesar/a_pesar fallo", exc_info=True)
        errores["pesajes"] = str(e)

    # --- Destete / Índice productivo (últimos 12 meses) ---
    destetes: list[dict] = []
    indice_productivo: list[dict] = []
    try:
        lim_destete = (hoy - timedelta(days=int(VENTANA_DESTETES_MESES * 30.44))).isoformat()
        filas_d = _filas_dict(db.query(
            """SELECT d.animal_id, d.fecha, d.peso_kg,
                      c.tag AS cria_tag, c.fecha_nacimiento AS cria_fnac,
                      m.tag AS madre_tag, m.nombre AS madre_nombre,
                      (SELECT p.peso_nacimiento FROM partos p
                        WHERE p.id_cria = d.animal_id
                        ORDER BY p.fecha DESC, p.id DESC LIMIT 1) AS peso_nacimiento
               FROM destetes d
               JOIN animales c ON c.id_animal = d.animal_id
               LEFT JOIN animales m ON m.id_animal = d.madre_id
               WHERE d.fecha IS NOT NULL AND d.fecha >= ?
               ORDER BY d.fecha DESC""", (lim_destete,)))
        acum: dict[str, list[float]] = {}
        nombres_madre: dict[str, str] = {}
        for r in filas_d:
            f_destete = to_date_safe(r["fecha"])
            fnac = to_date_safe(r["cria_fnac"])
            edad_dias = (f_destete - fnac).days if (f_destete and fnac and f_destete >= fnac) else None
            peso = r["peso_kg"]
            pn = r["peso_nacimiento"]
            ajustado = None
            gmd_pre = None
            try:
                if peso is not None and pn is not None and edad_dias:
                    ajustado = round(peso_ajustado_destete(peso, pn, edad_dias), 1)
                    gmd_pre = round(((float(peso) - float(pn)) / edad_dias) * 1000, 1)
            except Exception:
                ajustado = None
            if ajustado is not None and r["madre_tag"]:
                acum.setdefault(r["madre_tag"], []).append(ajustado)
                nombres_madre[r["madre_tag"]] = r["madre_nombre"]
            destetes.append({
                "tag": r["cria_tag"], "madre": r["madre_tag"],
                "fecha": r["fecha"], "edad_destete_dias": edad_dias,
                "peso_kg": peso, "peso_nacimiento": pn,
                "peso_ajustado_205": ajustado, "gmd_predestete_g_dia": gmd_pre,
            })
        promedios = [p for v in acum.values() for p in v]
        hato_prom = round(sum(promedios) / len(promedios), 1) if promedios else None
        for madre, pesos in acum.items():
            prom = sum(pesos) / len(pesos)
            indice_productivo.append({
                "madre": madre, "nombre": nombres_madre.get(madre),
                "n_crias": len(pesos),
                "peso_ajustado_prom": round(prom, 1),
                "indice_pct": round(prom / hato_prom * 100, 1) if hato_prom else None,
            })
        indice_productivo.sort(key=lambda x: x["indice_pct"] or 0, reverse=True)
    except Exception as e:
        logger.error("datos_carne seccion destetes fallo", exc_info=True)
        errores["destetes"] = str(e)

    # --- Proyección de destetes (vacas preñadas: FEP + 205d) ---
    proyeccion_destetes: list[dict] = []
    proyeccion_destetes_mes: list[dict] = []
    try:
        filas_v = _filas_dict(db.query(
            """SELECT a.tag, a.nombre, a.fecha_nacimiento,
                      (SELECT MAX(p.fecha) FROM partos p WHERE p.vaca_id = a.id_animal
                         AND (p.tipo_evento IS NULL OR p.tipo_evento NOT IN ('ABORTO', 'REABSORCION'))) AS ult_parto,
                      (SELECT dg.resultado FROM diagnosticos_gestacion dg WHERE dg.vaca_id = a.id_animal
                         ORDER BY dg.fecha DESC, dg.id DESC LIMIT 1) AS ult_diag_res,
                      (SELECT dg.fecha FROM diagnosticos_gestacion dg WHERE dg.vaca_id = a.id_animal
                         ORDER BY dg.fecha DESC, dg.id DESC LIMIT 1) AS ult_diag_fecha,
                      (SELECT dg.dias_gestacion FROM diagnosticos_gestacion dg WHERE dg.vaca_id = a.id_animal
                         ORDER BY dg.fecha DESC, dg.id DESC LIMIT 1) AS ult_diag_dias,
                      (SELECT s.fecha FROM servicios s WHERE s.vaca_id = a.id_animal
                         ORDER BY s.fecha DESC, s.id DESC LIMIT 1) AS ult_serv_fecha,
                      (SELECT s.fep_calculada FROM servicios s WHERE s.vaca_id = a.id_animal
                         ORDER BY s.fecha DESC, s.id DESC LIMIT 1) AS ult_serv_fep
               FROM animales a
               WHERE a.estado = 'ACTIVO' AND (a.sexo IS NULL OR LOWER(SUBSTR(a.sexo, 1, 1)) = 'h')"""))
        for r in filas_v:
            diag_res = str(r["ult_diag_res"] or "").upper()
            diag_f = to_date_safe(r["ult_diag_fecha"])
            serv_f = to_date_safe(r["ult_serv_fecha"])
            serv_fep = to_date_safe(r["ult_serv_fep"])
            ult_parto = to_date_safe(r["ult_parto"])
            prenada = False
            fep = None
            base = None
            if diag_f and (serv_f is None or diag_f >= serv_f):
                if "PREÑADA" in diag_res or "POSITIV" in diag_res:
                    prenada = True
                    base = "Diagnóstico"
                    dias_g = r["ult_diag_dias"]
                    if dias_g:
                        try:
                            fep = diag_f + timedelta(days=max(0, GESTACION_DIAS - int(dias_g)))
                        except Exception:
                            fep = None
                    fep = fep or serv_fep or (serv_f + timedelta(days=GESTACION_DIAS) if serv_f else None)
            elif serv_f and (ult_parto is None or serv_f > ult_parto):
                prenada = True
                base = "Servicio"
                fep = serv_fep or (serv_f + timedelta(days=GESTACION_DIAS))
            if not prenada or not fep:
                continue
            if ult_parto and ult_parto >= fep - timedelta(days=TOLERANCIA_PARTO_FEP_DIAS):
                continue
            if fep < hoy:
                continue  # FEP vencida: la cubre el reporte "debieron haber parido"
            destete_est = fep + timedelta(days=DIA_AJUSTE_DESTETE)
            proyeccion_destetes.append({
                "tag": r["tag"], "nombre": r["nombre"], "base": base,
                "fep": fep.isoformat(), "destete_estimado": destete_est.isoformat(),
            })
        proyeccion_destetes.sort(key=lambda x: x["destete_estimado"])
        agrup: dict[str, int] = {}
        for p in proyeccion_destetes:
            agrup[p["destete_estimado"][:7]] = agrup.get(p["destete_estimado"][:7], 0) + 1
        proyeccion_destetes_mes = [
            {"mes": m, "n": n} for m, n in sorted(agrup.items())
        ]
    except Exception as e:
        logger.error("datos_carne seccion proyeccion_destetes fallo", exc_info=True)
        errores["proyeccion_destetes"] = str(e)

    # --- Prueba de comportamiento (ranking GMD de machos) ---
    hasta_d = to_date_safe(hasta) or hoy
    desde_d = to_date_safe(desde) or (hasta_d - timedelta(days=PRUEBA_COMPORTAMIENTO_DIAS))
    prueba_animales: list[dict] = []
    prueba_promedio = None
    try:
        filas_p = _filas_dict(db.query(
            """SELECT a.tag, a.nombre, a.raza, a.fecha_nacimiento, p.fecha, p.peso_kg
               FROM pesajes p JOIN animales a ON a.id_animal = p.animal_id
               WHERE a.estado = 'ACTIVO' AND LOWER(SUBSTR(COALESCE(a.sexo, ''), 1, 1)) = 'm'
                 AND p.fecha IS NOT NULL AND p.peso_kg IS NOT NULL
                 AND p.fecha >= ? AND p.fecha <= ?
               ORDER BY a.id_animal ASC, p.fecha ASC, p.id ASC""",
            (desde_d.isoformat(), hasta_d.isoformat())))
        por_animal: dict[str, list] = {}
        for r in filas_p:
            por_animal.setdefault(r["tag"], []).append(r)
        for tag, pes in por_animal.items():
            if len(pes) < 2:
                continue
            primeros, ultimos = pes[0], pes[-1]
            f_ini = to_date_safe(primeros["fecha"])
            f_fin = to_date_safe(ultimos["fecha"])
            dias = (f_fin - f_ini).days if (f_ini and f_fin) else 0
            if dias <= 0:
                continue
            try:
                delta = float(ultimos["peso_kg"]) - float(primeros["peso_kg"])
            except (TypeError, ValueError):
                continue
            prueba_animales.append({
                "tag": tag, "nombre": primeros["nombre"], "raza": primeros["raza"],
                "peso_inicial": primeros["peso_kg"], "peso_final": ultimos["peso_kg"],
                "n_pesajes": len(pes), "dias_prueba": dias,
                "gmd_g_dia": round(delta / dias * 1000, 1),
            })
        if prueba_animales:
            prueba_animales.sort(key=lambda x: x["gmd_g_dia"], reverse=True)
            prueba_promedio = round(sum(a["gmd_g_dia"] for a in prueba_animales) / len(prueba_animales), 1)
    except Exception as e:
        logger.error("datos_carne seccion prueba_comportamiento fallo", exc_info=True)
        errores["prueba_comportamiento"] = str(e)

    out: dict[str, Any] = {
        "sin_pesar": {"nunca": sin_pesar_nunca, "vencidos": sin_pesar_vencidos},
        "sin_fecha_nacimiento_n": sin_fecha_nacimiento_n,
        "a_pesar_edad": a_pesar_edad,
        "destetes": destetes,
        "indice_productivo": indice_productivo,
        "proyeccion_destetes": proyeccion_destetes,
        "proyeccion_destetes_mes": proyeccion_destetes_mes,
        "tareas": datos_lista_trabajo(db, hoy),
        "prueba_comportamiento": {
            "desde": desde_d.isoformat(), "hasta": hasta_d.isoformat(),
            "animales": prueba_animales, "gmd_promedio": prueba_promedio,
            "n": len(prueba_animales),
            "negativos": sum(1 for a in prueba_animales if a["gmd_g_dia"] < 0),
        },
        "kpis": {
            "sin_pesar_nunca": len(sin_pesar_nunca),
            "sin_pesar_vencidos": len(sin_pesar_vencidos),
            "a_pesar_edad": len(a_pesar_edad),
            "activos": len(filas_pes),
            "destetes_12m": len(destetes),
            "proyeccion_destetes": len(proyeccion_destetes),
            "prueba_n": len(prueba_animales),
        },
    }
    if errores:
        out["errores"] = errores
    return out


def datos_sanidad(db: Database) -> dict:
    """Sanidad: retiros leche/carne con cuenta regresiva + últimos tratamientos."""
    hoy = date.today()
    hoy_iso = hoy.isoformat()
    errores: dict[str, str] = {}
    try:
        retiros = _filas_dict(db.query(
            """SELECT a.tag, a.nombre, t.producto, t.principio_activo, t.dosis, t.via,
                      t.fecha, t.dias_retiro_leche, t.dias_retiro_carne,
                      t.fecha_fin_retiro_leche, t.fecha_fin_retiro_carne FROM tratamientos t
                JOIN animales a ON a.id_animal = t.animal_id
                WHERE a.estado = 'ACTIVO'
                AND ((t.fecha_fin_retiro_leche IS NOT NULL AND t.fecha_fin_retiro_leche >= ?)
                 OR (t.fecha_fin_retiro_carne IS NOT NULL AND t.fecha_fin_retiro_carne >= ?))
                ORDER BY t.fecha DESC LIMIT 30""", (hoy_iso, hoy_iso)))
        for r in retiros:
            for k in ("fecha_fin_retiro_leche", "fecha_fin_retiro_carne"):
                if r.get(k):
                    try:
                        r[k + "_dias"] = (date.fromisoformat(str(r[k])[:10]) - hoy).days
                    except Exception:
                        r[k + "_dias"] = None
            # Estado operativo del retiro con días restantes (skill @plan-sanitario:
            # Fin = última dosis + días de retiro; se muestra la cuenta regresiva).
            d_leche = r.get("fecha_fin_retiro_leche_dias")
            d_carne = r.get("fecha_fin_retiro_carne_dias")
            dias = [d for d in (d_leche, d_carne) if isinstance(d, int)]
            r["dias_restantes"] = max(dias) if dias else None
            r["estado"] = "EN_RETIRO"
    except Exception as e:
        logger.error("seccion retiros fallo", exc_info=True)
        errores["retiros"] = str(e)
        retiros = []
    try:
        ultimos = _filas_dict(db.query(
            """SELECT a.tag, t.producto, t.principio_activo, t.dosis, t.via, t.fecha,
                      t.dias_retiro_leche, t.dias_retiro_carne FROM tratamientos t
                JOIN animales a ON a.id_animal = t.animal_id
                WHERE a.estado = 'ACTIVO' ORDER BY t.fecha DESC, t.id DESC LIMIT 20"""))
    except Exception as e:
        logger.error("seccion ultimos_tratamientos fallo", exc_info=True)
        errores["ultimos_tratamientos"] = str(e)
        ultimos = []
    out: dict[str, Any] = {"retiros": retiros, "ultimos_tratamientos": ultimos,
                           "tareas": datos_lista_trabajo(db)}
    if errores:
        out["errores"] = errores
    return out


def _enriquecer_rotacion_potreros(
    db: Database, potreros: list[dict], hoy_date: Optional[date] = None
) -> list[dict]:
    """Anota potreros reales con ocupación/reposo Voisin y conteo de activos.

    Compartido por ``datos_pasturas`` y el gráfico ``mapa_potreros`` para que
    ambos reporten exactamente el mismo universo y los mismos días de rotación
    (el conteo usa el potrero vigente: ``potrero_id`` y, si falta, el último
    traslado, igual que POTRERO_ACTUAL_EXPR). Muta y devuelve la lista recibida.
    """
    hoy_date = hoy_date or date.today()
    from ..utils import to_date

    for p in potreros:
        p["total_animales"] = 0

    # Conteo dinámico de animales activos y fecha de ingreso más reciente por potrero
    info_por_pot: dict[int, dict] = {}
    try:
        sql_anim = """
            WITH ult_traslado AS (
                SELECT animal_id, potrero_destino, fecha,
                       ROW_NUMBER() OVER (PARTITION BY animal_id ORDER BY fecha DESC, id DESC) as rn
                FROM traslados WHERE potrero_destino IS NOT NULL
            )
            SELECT COALESCE(a.potrero_id, ut.potrero_destino) as pot_id,
                   COUNT(*) as total_animales,
                   MAX(ut.fecha) as ult_fecha_ingreso
            FROM animales a
            LEFT JOIN ult_traslado ut ON ut.animal_id = a.id_animal AND ut.rn = 1
            WHERE a.estado = 'ACTIVO' AND COALESCE(a.potrero_id, ut.potrero_destino) IS NOT NULL
            GROUP BY COALESCE(a.potrero_id, ut.potrero_destino)
        """
        for f in db.query(sql_anim):
            info_por_pot[f["pot_id"]] = dict(f)
    except Exception:
        logger.error("error calculando animales por potrero en pasturas", exc_info=True)

    # Última salida registrada para potreros en reposo
    info_salida: dict[int, str] = {}
    try:
        sql_sal = """
            SELECT potrero_origen, MAX(fecha) as ult_fecha_salida
            FROM traslados
            WHERE potrero_origen IS NOT NULL
            GROUP BY potrero_origen
        """
        for f in db.query(sql_sal):
            if f["potrero_origen"] is not None and f["ult_fecha_salida"]:
                info_salida[f["potrero_origen"]] = f["ult_fecha_salida"]
    except Exception:
        logger.error("error calculando fechas de salida en pasturas", exc_info=True)

    for p in potreros:
        pid = p["id"]
        anim = info_por_pot.get(pid)
        n_anim = anim["total_animales"] if anim else 0
        p["total_animales"] = n_anim

        if n_anim > 0:
            # Potrero ocupado
            f_ing = (anim.get("ult_fecha_ingreso") if anim else None) or p.get("fecha_entrada")
            dias_ocup = None
            if f_ing and to_date(f_ing):
                dias_ocup = max(1, (hoy_date - to_date(f_ing)).days)
            elif p.get("dias_ocupacion") and int(p["dias_ocupacion"]) > 0:
                dias_ocup = int(p["dias_ocupacion"])

            p["dias_ocupacion"] = dias_ocup
            p["dias_reposo"] = None  # En pastoreo activo

            if dias_ocup is not None:
                if dias_ocup <= 3:
                    p["semaforo"] = "🟢"
                    p["estado_rotacion"] = f"Pastoreo óptimo ({dias_ocup} d)"
                elif dias_ocup <= 6:
                    p["semaforo"] = "🟡"
                    p["estado_rotacion"] = f"Rotar pronto ({dias_ocup} d)"
                else:
                    p["semaforo"] = "🔴"
                    p["estado_rotacion"] = f"Sobreocupado ({dias_ocup} d)"
            else:
                p["semaforo"] = "🟢"
                p["estado_rotacion"] = "Pastoreo activo"
        else:
            # Potrero desocupado / en reposo
            p["dias_ocupacion"] = None
            dias_rep = None
            f_sal = p.get("fecha_salida") or info_salida.get(pid)
            if f_sal and to_date(f_sal):
                dias_rep = max(0, (hoy_date - to_date(f_sal)).days)
            elif p.get("dias_reposo") is not None:
                try:
                    dias_rep = int(p["dias_reposo"])
                except Exception:
                    dias_rep = None

            p["dias_reposo"] = dias_rep
            if dias_rep is not None and dias_rep >= 30:
                p["semaforo"] = "🟢"
                p["estado_rotacion"] = f"Listo pastoreo ({dias_rep} d)"
            elif dias_rep is not None:
                p["semaforo"] = "🌱"
                p["estado_rotacion"] = f"En reposo ({dias_rep} d)"
            else:
                p["semaforo"] = "🌱"
                p["estado_rotacion"] = "En reposo"
    return potreros


def datos_pasturas(db: Database) -> dict:
    """Pasturas: ocupación Voisin (semáforo), reposo y último NDVI."""
    errores: dict[str, str] = {}
    try:
        # Solo potreros con geometría real (Fase B del plan geoespacial)
        # — mismo criterio que Database.resumen_ndvi_finca(): los
        # códigos legacy (numéricos/L/G) no son potreros reales/actuales
        # de la finca (confirmado por el usuario contra el reporte
        # nativo de Software Ganadero SG) y no deben listarse como si
        # fueran potreros activos.
        potreros = _filas_dict(db.query(
            "SELECT id, nombre, codigo, area_has, dias_ocupacion, dias_reposo, "
            "fecha_entrada, fecha_salida FROM potreros "
            f"WHERE {SQL_POTRERO_REAL} ORDER BY nombre"))
    except Exception as e:
        logger.error("seccion potreros fallo", exc_info=True)
        errores["potreros"] = str(e)
        potreros = []
    _enriquecer_rotacion_potreros(db, potreros)
    try:
        ndvi = _filas_dict(db.query(
            """SELECT p.nombre potrero, n.fecha, n.ndvi_promedio, n.biomasa_estimada_kg_ha,
                      n.aforo_estimado_kg_m2, n.cobertura_nubes_pct, n.fuente
               FROM monitoreo_satelital_ndvi n
               JOIN potreros p ON p.id = n.potrero_id
               ORDER BY n.id DESC LIMIT 25"""
        ))
    except Exception as e:
        logger.error("seccion ndvi_reciente fallo", exc_info=True)
        errores["ndvi_reciente"] = str(e)
        ndvi = []

    satelite_resumen = {}
    try:
        filas_sat = _filas_dict(db.query(
            f"""SELECT p.id, p.nombre, p.area_has, n.fecha, n.ndvi_promedio,
                      n.biomasa_estimada_kg_ha, n.aforo_estimado_kg_m2, n.fuente, n.cobertura_nubes_pct
                FROM potreros p
                JOIN monitoreo_satelital_ndvi n ON n.id = (
                    SELECT id FROM monitoreo_satelital_ndvi
                    WHERE potrero_id = p.id ORDER BY id DESC LIMIT 1
                )
                WHERE {potreros_reales_where("p")}"""
        ))
        if filas_sat:
            total_sar = sum(1 for f in filas_sat if "SENTINEL-1" in (f.get("fuente") or "").upper() or "SAR" in (f.get("fuente") or "").upper())
            total_s2 = sum(1 for f in filas_sat if "SENTINEL-2" in (f.get("fuente") or "").upper())
            prom_ndvi = sum(f["ndvi_promedio"] for f in filas_sat if f.get("ndvi_promedio") is not None) / len(filas_sat)
            biomasas = [f["biomasa_estimada_kg_ha"] for f in filas_sat if f.get("biomasa_estimada_kg_ha") is not None]
            prom_bio = sum(biomasas) / len(biomasas) if biomasas else None
            aforos = [f["aforo_estimado_kg_m2"] for f in filas_sat if f.get("aforo_estimado_kg_m2") is not None]
            prom_af = sum(aforos) / len(aforos) if aforos else None
            fechas = [f["fecha"] for f in filas_sat if f.get("fecha")]
            ult_fecha = max(fechas) if fechas else None
            
            satelite_resumen = {
                "total_potreros": len(filas_sat),
                "total_sar": total_sar,
                "total_optico": total_s2,
                "promedio_ndvi": round(prom_ndvi, 3),
                "promedio_biomasa_kg_ha": round(prom_bio, 1) if prom_bio is not None else None,
                "promedio_aforo_kg_m2": round(prom_af, 2) if prom_af is not None else None,
                "ultima_fecha": ult_fecha,
                "modo_activo": "Radar SAR Sentinel-1 (Todo Clima)" if total_sar > 0 else "Óptico Sentinel-2",
                "cobertura_clima": "100% Todo Clima (Microondas C-band)" if total_sar > 0 else "Óptico (Sensible a nubes)"
            }
    except Exception as e:
        logger.error("seccion satelite_resumen fallo", exc_info=True)
        errores["satelite_resumen"] = str(e)
    try:
        pluviometria = _filas_dict(db.query(
            """SELECT fecha, mm_lluvia, observaciones FROM pluviometria 
               ORDER BY fecha DESC LIMIT 15"""
        ))
    except Exception as e:
        logger.error("seccion pluviometria_reciente fallo", exc_info=True)
        errores["pluviometria_reciente"] = str(e)
        pluviometria = []
    try:
        aforos = _filas_dict(db.query(
            """SELECT p.nombre potrero, af.fecha, af.aforo_kg_m2, af.pct_ms FROM aforos_historico af
               JOIN potreros p ON p.id = af.potrero_id
               ORDER BY af.fecha DESC LIMIT 15"""
        ))
    except Exception as e:
        logger.error("seccion aforos_recientes fallo", exc_info=True)
        errores["aforos_recientes"] = str(e)
        aforos = []
    try:
        from .pronostico import obtener_pronostico_para_despacho, interpretar_pronostico
        _pron = obtener_pronostico_para_despacho(db, cache_ttl_horas=0.5)
        if _pron:
            _curr_past = _pron.get("current") if isinstance(_pron, dict) else None
            pronostico = {
                "dias": [
                    {
                        "fecha": d["fecha"].isoformat() if hasattr(d["fecha"], "isoformat") else str(d["fecha"]),
                        "temp_max_c": d.get("temp_max_c"),
                        "temp_min_c": d.get("temp_min_c"),
                        "lluvia_mm": d.get("lluvia_mm"),
                        "prob_lluvia_pct": d.get("prob_lluvia_pct"),
                    }
                    for d in _pron.get("dias", [])
                ],
                "current": _curr_past,
                "esta_lloviendo": bool(_curr_past.get("esta_lloviendo", False)) if isinstance(_curr_past, dict) else False,
                "recomendaciones": interpretar_pronostico(_pron),
                "desactualizado_horas": _pron.get("desactualizado_horas"),
            }
        else:
            pronostico = None
    except Exception as e:
        logger.error("seccion pronostico fallo", exc_info=True)
        errores["pronostico"] = str(e)
        pronostico = None

    try:
        spi_sequia = _filas_dict(db.ultimos_spi_sequia())
    except Exception as e:
        logger.error("seccion spi_sequia fallo", exc_info=True)
        errores["spi_sequia"] = str(e)
        spi_sequia = []

    out: dict[str, Any] = {
        "potreros": potreros,
        "ndvi_reciente": ndvi,
        "satelite_resumen": satelite_resumen,
        "pluviometria_reciente": pluviometria,
        "aforos_recientes": aforos,
        "pronostico": pronostico,
        "spi_sequia": spi_sequia,
    }
    # Mismo criterio que Inventario: activos cuyo vigente es NULL o legacy
    # no pertenecen a ningún potrero real → "Sin potrero".
    # Una sola consulta (sin N+1 por animal) con el mismo criterio.
    try:
        cond_sin_past = potreros_reales_where("p")
        fila_sin_past = db.query_one(
            f"WITH {ULT_TRASLADO_CTE} "
            "SELECT COUNT(*) n FROM animales a "
            "LEFT JOIN ult_traslado ut ON ut.animal_id = a.id_animal AND ut.rn = 1 "
            f"LEFT JOIN potreros p ON p.id = {POTRERO_ACTUAL_EXPR} AND {cond_sin_past} "
            "WHERE a.estado = 'ACTIVO' AND p.id IS NULL"
        )
        out["sin_potrero"] = int(fila_sin_past["n"]) if fila_sin_past else 0
    except Exception:
        logger.error("seccion sin_potrero fallo", exc_info=True)
        out["sin_potrero"] = 0
    if errores:
        out["errores"] = errores
    return out


def animales_de_potrero(db: Database, potrero_ref: str | int, hoy: Optional[date] = None) -> dict:
    """Retorna los animales ACTIVOS en el potrero indicado, con su clasificación
    zootécnica SG (NV, VS, VP, CH, CM, HL, ML, MC, TR/RP), edad y días en el potrero.
    Cumple estrictamente la Regla Fundamental de Inventario (estado = 'ACTIVO').
    """
    hoy_date = hoy or date.today()
    estados_lac = None  # VP/VS con la regla del lote de ordeño (engine/lactancia.py)
    from ..utils import to_date, normalizar

    p_row = None
    pot_id = None
    if isinstance(potrero_ref, int) or (isinstance(potrero_ref, str) and str(potrero_ref).isdigit()):
        pot_id = int(potrero_ref)
        p_row = db.get_potrero(pot_id)

    if not p_row:
        pot_id = db.resolve_potrero(potrero_ref)
        if pot_id:
            p_row = db.get_potrero(pot_id)

    if not p_row:
        norm_ref = normalizar(str(potrero_ref)).strip().upper()
        if norm_ref in ("SIN POTRERO", "SIN_POTRERO", "NINGUNO", "NULL", "SIN"):
            pot_id = -1
            nom_potrero = "Sin potrero"
            p_row = {"id": -1, "nombre": "Sin potrero", "codigo": "SIN"}
        else:
            todos_p = db.query("SELECT * FROM potreros")
            for p in todos_p:
                nom_p = normalizar(p["nombre"] or p["codigo"] or "").strip().upper()
                if nom_p and (norm_ref == nom_p or norm_ref in nom_p):
                    p_row = p
                    pot_id = p["id"]
                    break

    if not p_row or pot_id is None:
        return {
            "ok": False,
            "error": f"Potrero '{potrero_ref}' no encontrado.",
            "animales": [],
            "total": 0,
        }

    nom_potrero = p_row["nombre"] or p_row["codigo"] or f"Potrero #{pot_id}"

    if pot_id == -1:
        sql = """
            WITH ult_traslado AS (
                SELECT animal_id, potrero_destino, fecha,
                       ROW_NUMBER() OVER (PARTITION BY animal_id ORDER BY fecha DESC, id DESC) as rn
                FROM traslados WHERE potrero_destino IS NOT NULL
            )
            SELECT a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, a.notas,
                   a.raza, a.color,
                   COALESCE(a.potrero_id, ut.potrero_destino) as pot_actual,
                   ut.fecha as fecha_ingreso
            FROM animales a
            LEFT JOIN ult_traslado ut ON ut.animal_id = a.id_animal AND ut.rn = 1
            WHERE a.estado = 'ACTIVO' AND COALESCE(a.potrero_id, ut.potrero_destino) IS NULL
            ORDER BY a.tag ASC
        """
        filas = db.query(sql)
    else:
        sql = """
            WITH ult_traslado AS (
                SELECT animal_id, potrero_destino, fecha,
                       ROW_NUMBER() OVER (PARTITION BY animal_id ORDER BY fecha DESC, id DESC) as rn
                FROM traslados WHERE potrero_destino IS NOT NULL
            )
            SELECT a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, a.notas,
                   a.raza, a.color,
                   COALESCE(a.potrero_id, ut.potrero_destino) as pot_actual,
                   ut.fecha as fecha_ingreso
            FROM animales a
            LEFT JOIN ult_traslado ut ON ut.animal_id = a.id_animal AND ut.rn = 1
            WHERE a.estado = 'ACTIVO' AND COALESCE(a.potrero_id, ut.potrero_destino) = ?
            ORDER BY a.tag ASC
        """
        filas = db.query(sql, (pot_id,))

    animales_out = []
    conteo_cat: dict[str, int] = {}

    for f in filas:
        aid = f["id_animal"]
        tag = f["tag"] or str(aid)
        nombre = f["nombre"] or "—"
        sexo = (f["sexo"] or "").strip().lower()
        es_hembra = bool(sexo.startswith("h") or sexo.startswith("f") or sexo in ("vaca", "novilla", "ternera"))

        # Edad
        f_nac = to_date(f["fecha_nacimiento"])
        edad_dias = max(0, (hoy_date - f_nac).days) if f_nac else None
        if f_nac and edad_dias is not None:
            if edad_dias < 30:
                edad_str = f"{edad_dias}d"
            elif edad_dias < 365:
                meses = edad_dias // 30
                edad_str = f"{meses}m"
            else:
                anios = edad_dias // 365
                meses_rem = (edad_dias % 365) // 30
                edad_str = f"{anios}a {meses_rem}m" if meses_rem > 0 else f"{anios}a"
        else:
            edad_str = "S/D"

        # Días en potrero
        f_ing = to_date(f["fecha_ingreso"])
        if f_ing:
            dias_pot = max(0, (hoy_date - f_ing).days)
        else:
            dias_pot = None

        # Categoría SG
        if es_hembra:
            if edad_dias is not None and edad_dias < 365:
                cat = "CH"
                cat_desc = "Cria Hembra (<1 año)"
            elif edad_dias is not None and edad_dias < 730:
                cat = "HL"
                cat_desc = "Hembra Levante (1-2 años)"
            else:
                p_ult = db.ultimo_parto(aid)
                if p_ult and p_ult["fecha"] and to_date(p_ult["fecha"]):
                    dp = (hoy_date - to_date(p_ult["fecha"])).days
                    if estados_lac is None:
                        estados_lac = _estados_lactancia(db, hoy_date)
                    if not _es_seca(estados_lac, aid, dp):
                        cat = "VP"
                        cat_desc = "Vaca Parida (en ordeño)"
                    else:
                        cat = "VS"
                        cat_desc = "Vaca Seca / Escotera"
                else:
                    cat = "NV"
                    cat_desc = "Novilla de Vientre (>=2 años)"
        else:
            nom_m = f"{f['nombre'] or ''} {f['notas'] or ''} {f['tag'] or ''}".upper()
            if "REPRODUCTOR" in nom_m or "PADRON" in nom_m or "TORO" in nom_m or (edad_dias is not None and edad_dias >= 1095):
                cat = "TR"
                cat_desc = "Toro Reproductor"
            elif edad_dias is not None and edad_dias < 365:
                cat = "CM"
                cat_desc = "Cría Macho (<1 año)"
            elif edad_dias is not None and edad_dias < 730:
                cat = "ML"
                cat_desc = "Macho Levante (1-2 años)"
            else:
                cat = "MC"
                cat_desc = "Macho Ceba / Torete (>2 años)"

        conteo_cat[cat] = conteo_cat.get(cat, 0) + 1

        animales_out.append({
            "id_animal": aid,
            "tag": tag,
            "nombre": nombre,
            "sexo": "Hembra" if es_hembra else "Macho",
            "edad": edad_str,
            "edad_dias": edad_dias,
            "estado": cat,
            "estado_desc": cat_desc,
            "categoria_sg": cat,
            "categoria_desc": cat_desc,
            "dias_en_potrero": dias_pot,
            "dias_texto": f"{dias_pot} d" if dias_pot is not None else "—",
            "fecha_ingreso": str(f["fecha_ingreso"]) if f["fecha_ingreso"] else None,
            "descripcion": descripcion_corta_animal(f["color"], f["raza"], f["notas"]),
        })

    p_dict = dict(p_row) if p_row else {}
    return {
        "ok": True,
        "potrero": {
            "id": pot_id,
            "nombre": nom_potrero,
            "codigo": p_dict.get("codigo"),
            "area_has": p_dict.get("area_has"),
            "dias_ocupacion": p_dict.get("dias_ocupacion"),
            "dias_reposo": p_dict.get("dias_reposo"),
        },
        "potrero_nombre": nom_potrero,
        "total": len(animales_out),
        "total_animales": len(animales_out),
        "resumen_categorias": conteo_cat,
        "animales": animales_out,
    }


_NOTA_SISTEMA = re.compile(r"\[[^\]]*\]")


def descripcion_corta_animal(color, raza, notas, maximo: int = 90) -> str:
    """Señas para reconocer el animal en el potrero (Jaime, 2026-11-29: "la
    foto del animal y una pequeña descripción ayudarían al hacer el
    inventario"): color, raza y la nota escrita a mano, en una línea corta.
    Las marcas que deja el sistema en las notas ("[Rectificación arete: …]",
    "[Fusión …]") no describen al animal y se quitan."""
    partes = []
    for v in (color, raza):
        t = " ".join(str(v or "").split())
        if t and t not in ("—", "-", "S/D") and t.upper() not in (x.upper() for x in partes):
            partes.append(t)
    nota = " ".join(_NOTA_SISTEMA.sub(" ", str(notas or "")).split()).strip(" .·-")
    if nota:
        partes.append(nota)
    texto = " · ".join(partes)
    if len(texto) > maximo:
        texto = texto[: maximo - 1].rstrip(" ·,.;") + "…"
    return texto


# Resumen por potrero (Jaime 2026-12-27): ver de un vistazo si una vaca está
# mal clasificada. Horra = vaca que ya parió, sin cría al pie y que no se
# ordeña (preñada o no); nunca una novilla. Cada animal va en un solo grupo.
GRUPOS_POTRERO = [  # (clave, plural, singular)
    ("leche", "Dando leche", "Dando leche"),
    ("cria", "Con cría (a toda leche)", "Con cría (a toda leche)"),
    ("seca_cria", "Secas con cría al pie", "Seca con cría al pie"),
    ("horra", "Horras", "Horra"),
    ("novilla", "Novillas", "Novilla"),
    ("cria_animal", "Crías", "Cría"),
    ("macho", "Machos y toros", "Macho"),
    ("otro", "Otros", "Otro"),
]


def _madres_con_cria_al_pie(db: Database, hoy: date) -> set:
    """ids de vacas con una cría ACTIVA sin destete y de menos de 2 años."""
    lim = (hoy - timedelta(days=730)).isoformat()
    return {r["madre_id"] for r in db.query(
        "SELECT DISTINCT a.madre_id FROM animales a WHERE a.estado = 'ACTIVO' AND a.madre_id IS NOT NULL "
        "AND a.id_animal NOT IN (SELECT animal_id FROM destetes) "
        "AND (a.fecha_nacimiento IS NULL OR a.fecha_nacimiento >= ?)", (lim,))}


def grupo_potrero(cat_sg: str, aid: int, estados_lac: dict, madres_cria: set) -> str:
    """Grupo del resumen por potrero para un animal ACTIVO."""
    e = estados_lac.get(aid)
    if e:  # vaca con parto válido
        if e["estado"] == "EN_ORDENO":
            return "leche"
        if e["estado"] == "PAUSADA":
            return "cria"
        return "seca_cria" if aid in madres_cria else "horra"
    if cat_sg in ("VP", "VS"):
        return "horra"
    if cat_sg in ("NV", "HL"):
        return "novilla"
    if cat_sg in ("CH", "CM"):
        return "cria_animal"
    if cat_sg in ("TR", "ML", "MC"):
        return "macho"
    return "otro"


def listado_potreros(db: Database, hoy: Optional[date] = None) -> dict:
    """Todos los potreros con animales ACTIVOS y la lista de cada uno, en una
    sola respuesta. Es la pantalla "Potreros" del operario: la descarga una vez
    con señal y luego verifica en campo sin internet (el service worker guarda
    la última copia). Usa ``animales_de_potrero`` para que la categoría sea la
    misma de Pasturas. Regla Fundamental de Inventario: solo estado = 'ACTIVO'.
    """
    filas = db.query("""
        WITH ult_traslado AS (
            SELECT animal_id, potrero_destino,
                   ROW_NUMBER() OVER (PARTITION BY animal_id ORDER BY fecha DESC, id DESC) as rn
            FROM traslados WHERE potrero_destino IS NOT NULL
        )
        SELECT COALESCE(a.potrero_id, ut.potrero_destino) as pot_actual, COUNT(*) as n
        FROM animales a
        LEFT JOIN ult_traslado ut ON ut.animal_id = a.id_animal AND ut.rn = 1
        WHERE a.estado = 'ACTIVO'
        GROUP BY pot_actual
    """)
    try:
        fotos = db.fotos_principales_activos()
    except Exception:
        logger.error("fotos de potreros fallo", exc_info=True)
        fotos = {}
    try:
        vistas = db.fotos_vistas_activos()
    except Exception:
        logger.error("fotos por lado de potreros fallo", exc_info=True)
        vistas = {}

    def _mini(tag) -> Optional[str]:
        ruta = fotos.get(str(tag or "").strip().upper())
        return f"/media/mini/{_ruta_relativa_media(ruta)}" if ruta else None

    def _vistas(tag) -> list[dict]:
        """Los lados con foto (izquierdo, derecho, cara, atrás), en orden."""
        por_lado = vistas.get(str(tag or "").strip().upper()) or {}
        return [{"vista": v, "foto": f"/media/mini/{_ruta_relativa_media(por_lado[v])}"}
                for v in db.VISTAS_FOTO if por_lado.get(v)]

    hoy_d = hoy or date.today()
    try:
        estados_lac = _estados_lactancia(db, hoy_d)
        madres_cria = _madres_con_cria_al_pie(db, hoy_d)
    except Exception:
        logger.error("grupos de potrero fallo", exc_info=True)
        estados_lac, madres_cria = {}, set()

    potreros = []
    for f in filas:
        pid = f["pot_actual"]
        if pid is not None and not db.get_potrero(int(pid)):
            continue  # potrero borrado al que algún animal todavía apunta
        res = animales_de_potrero(db, "SIN POTRERO" if pid is None else int(pid), hoy=hoy)
        if not res.get("ok") or not res.get("total"):
            continue
        potreros.append({
            "id": res["potrero"]["id"],
            "nombre": res["potrero_nombre"],
            "total": res["total"],
            "animales": [
                {"tag": a["tag"], "nombre": a["nombre"], "sexo": a["sexo"], "edad": a["edad"],
                 "categoria": a["categoria_sg"], "categoria_desc": a["categoria_desc"],
                 "foto": _mini(a["tag"]), "vistas": _vistas(a["tag"]),
                 "desc": a.get("descripcion") or "",
                 "grupo": grupo_potrero(a["categoria_sg"], a["id_animal"], estados_lac, madres_cria)}
                for a in res["animales"]
            ],
        })
    potreros.sort(key=lambda p: (p["id"] == -1, str(p["nombre"]).upper()))
    return {
        "ok": True,
        "fecha": (hoy or date.today()).isoformat(),
        "total_animales": sum(p["total"] for p in potreros),
        "grupos": [{"clave": k, "nombre": n, "uno": u} for k, n, u in GRUPOS_POTRERO],
        "potreros": potreros,
    }


def animales_por_grupo_inventario(
    db: Database,
    tipo: str,
    valor: str,
    sexo: Optional[str] = None,
    hoy: Optional[date] = None,
) -> dict:
    """Retorna los animales ACTIVOS de un grupo del inventario (Estructura del hato,
    Categorías de edad / Brackets, Distribución por potrero, o Pirámide).
    Cumple estrictamente la Regla Fundamental de Inventario (estado = 'ACTIVO').
    """
    hoy_date = hoy or date.today()
    estados_lac = None  # VP/VS con la regla del lote de ordeño (engine/lactancia.py)
    from ..utils import to_date, normalizar

    tipo_norm = (tipo or "").strip().lower()
    valor_norm = normalizar(str(valor or "")).strip().lower()
    sexo_norm = (sexo or "").strip().upper()

    # Si el tipo es potrero, delegar a animales_de_potrero
    if tipo_norm in ("potrero", "potreros"):
        res = animales_de_potrero(db, valor, hoy=hoy_date)
        if res.get("ok"):
            return {
                "ok": True,
                "tipo": "potrero",
                "valor": valor,
                "titulo": f"Potrero: {res.get('potrero_nombre', valor)}",
                "total": res.get("total", 0),
                "total_animales": res.get("total_animales", 0),
                "resumen_categorias": res.get("resumen_categorias", {}),
                "animales": res.get("animales", []),
            }

    sql = """
        WITH ult_traslado AS (
            SELECT animal_id, potrero_destino, fecha, lote,
                   ROW_NUMBER() OVER (PARTITION BY animal_id ORDER BY fecha DESC, id DESC) as rn
            FROM traslados
        ),
        ult_parto AS (
            SELECT vaca_id, MAX(fecha) as ult_parto_fecha
            FROM partos
            GROUP BY vaca_id
        )
        SELECT a.id_animal, a.tag, a.nombre, a.sexo, a.raza, a.fecha_nacimiento, a.madre_id, a.notas,
               COALESCE(a.potrero_id, ut.potrero_destino) as pot_id,
               p.nombre as potrero_nombre,
               ut.fecha as fecha_traslado,
               up.ult_parto_fecha
        FROM animales a
        LEFT JOIN ult_traslado ut ON ut.animal_id = a.id_animal AND ut.rn = 1
        LEFT JOIN ult_parto up ON up.vaca_id = a.id_animal
        LEFT JOIN potreros p ON p.id = COALESCE(a.potrero_id, ut.potrero_destino)
        WHERE a.estado = 'ACTIVO'
        ORDER BY a.tag ASC
    """
    filas = _filas_dict(db.query(sql))

    todos = []
    for a in filas:
        aid = a["id_animal"]
        tag = a["tag"] or str(aid)
        nombre = a["nombre"] or "—"

        fn = to_date(a["fecha_nacimiento"])
        if not fn:
            p = db.query_one(
                "SELECT fecha FROM partos WHERE id_cria = ? AND (vaca_id IS NULL OR vaca_id != ?) ORDER BY fecha DESC LIMIT 1",
                (aid, aid),
            )
            if p and p["fecha"]:
                fn = to_date(p["fecha"])
            elif a["madre_id"] and a["madre_id"] != aid:
                p_m = db.query_one(
                    "SELECT fecha FROM partos WHERE vaca_id = ? AND fecha IS NOT NULL ORDER BY fecha DESC LIMIT 1",
                    (a["madre_id"],),
                )
                if p_m and p_m["fecha"]:
                    d_m = to_date(p_m["fecha"])
                    if d_m and (hoy_date - d_m).days <= 450:
                        fn = d_m

        edad_dias = max(0, (hoy_date - fn).days) if fn else None
        if fn and edad_dias is not None:
            if edad_dias < 30:
                edad_str = f"{edad_dias}d"
            elif edad_dias < 365:
                edad_str = f"{edad_dias // 30}m"
            else:
                anios = edad_dias // 365
                meses_rem = (edad_dias % 365) // 30
                edad_str = f"{anios}a {meses_rem}m" if meses_rem > 0 else f"{anios}a"
        else:
            edad_str = "S/D"

        s_raw = (a["sexo"] or "").strip().lower()
        if not s_raw or s_raw in ("i", "indefinido", "indeterminado", "desconocido", "?"):
            p_cria = db.query_one(
                "SELECT sexo_cria FROM partos WHERE id_cria = ? AND sexo_cria IS NOT NULL ORDER BY fecha DESC LIMIT 1",
                (aid,),
            )
            if p_cria and p_cria["sexo_cria"]:
                s_raw = p_cria["sexo_cria"].strip().lower()

        es_macho = bool(s_raw.startswith("m") or s_raw in ("macho", "toro", "ternero", "novillo", "buey"))
        es_hembra = bool(s_raw.startswith("h") or s_raw in ("hembra", "vaca", "novilla", "ternera"))

        cat_sg = "S/C"
        cat_desc = "Sin clasificar"
        bracket = "Sin clasificar"
        pir_banda = "Desconocida"
        estado_reprod = ""

        if es_hembra:
            sexo_str = "Hembra"
            if edad_dias is not None and edad_dias < 365:
                cat_sg = "CH"
                cat_desc = "Cría hembra"
                bracket = "Hembras <1 año"
                pir_banda = "< 1 año"
                estado_reprod = "Cría al pie"
            elif edad_dias is not None and edad_dias < 730:
                cat_sg = "HL"
                cat_desc = "Levante hembra"
                bracket = "Hembras 1-2 años"
                pir_banda = "1 - 2 años"
                estado_reprod = "Levante"
            else:
                pir_banda = "2+ años"
                if edad_dias is not None:
                    if edad_dias < 1460:
                        bracket = "Hembras 2-4 años"
                    elif edad_dias <= 2921:
                        bracket = "Hembras 4-8 años"
                    elif edad_dias <= 3651:
                        bracket = "Hembras 8-10 años"
                    else:
                        bracket = "Hembras >10 años"
                else:
                    bracket = "Hembras >10 años"

                ult_p = a.get("ult_parto_fecha")
                if ult_p and to_date(ult_p):
                    del_dias = (hoy_date - to_date(ult_p)).days
                    if estados_lac is None:
                        estados_lac = _estados_lactancia(db, hoy_date)
                    if not _es_seca(estados_lac, a["id_animal"], del_dias):
                        cat_sg = "VP"
                        cat_desc = "Vaca parida"
                        estado_reprod = f"Parida ({del_dias} DEL)"
                    else:
                        cat_sg = "VS"
                        cat_desc = "Vaca seca"
                        estado_reprod = f"Seca ({del_dias} DEL)"
                else:
                    cat_sg = "NV"
                    cat_desc = "Novilla de vientre"
                    estado_reprod = "Novilla de vientre"
        elif es_macho:
            sexo_str = "Macho"
            nom_m = f"{a['nombre'] or ''} {a['notas'] or ''} {a['tag'] or ''}".upper()
            if "REPRODUCTOR" in nom_m or "PADRON" in nom_m or "TORO" in nom_m or (edad_dias is not None and edad_dias >= 1095):
                cat_sg = "TR"
                cat_desc = "Reproductor"
                bracket = "Reproductor"
                pir_banda = "2+ años"
                estado_reprod = "Toro reproductor"
            elif edad_dias is not None and edad_dias < 365:
                cat_sg = "CM"
                cat_desc = "Cría macho"
                bracket = "Machos <1 año"
                pir_banda = "< 1 año"
                estado_reprod = "Cría al pie"
            elif edad_dias is not None and edad_dias < 730:
                cat_sg = "ML"
                cat_desc = "Levante macho"
                bracket = "Machos 1-2 años"
                pir_banda = "1 - 2 años"
                estado_reprod = "Levante"
            else:
                cat_sg = "MC"
                cat_desc = "Macho de ceba/levante adulto"
                bracket = "Machos >2 años"
                pir_banda = "2+ años"
                estado_reprod = "Ceba / Engorde"
        else:
            sexo_str = "Indefinido"
            cat_sg = "MC"
            cat_desc = "Macho de ceba/levante adulto"
            bracket = "Sin clasificar"
            pir_banda = "Desconocida"

        pot_nom = a["potrero_nombre"] or "Sin potrero"
        f_ing = to_date(a["fecha_traslado"])
        dias_pot = max(0, (hoy_date - f_ing).days) if f_ing else None

        todos.append({
            "id_animal": aid,
            "tag": tag,
            "nombre": nombre,
            "sexo": sexo_str,
            "edad": edad_str,
            "edad_dias": edad_dias,
            "categoria_sg": cat_sg,
            "categoria_desc": cat_desc,
            "bracket": bracket,
            "piramide_banda": pir_banda,
            "potrero_id": a["pot_id"],
            "potrero_nombre": pot_nom,
            "dias_en_potrero": dias_pot,
            "dias_texto": f"{dias_pot} d" if dias_pot is not None else "—",
            "estado_reprod": estado_reprod,
        })

    filtrados = []
    titulo = valor

    if tipo_norm in ("estructura", "categoria_sg", "categoria"):
        for anim in todos:
            c_desc_norm = normalizar(anim["categoria_desc"]).strip().lower()
            c_sg_norm = anim["categoria_sg"].strip().lower()
            if valor_norm in (c_desc_norm, c_sg_norm) or c_desc_norm.startswith(valor_norm) or valor_norm in c_desc_norm:
                filtrados.append(anim)
        titulo = f"Estructura del hato: {valor}"

    elif tipo_norm in ("bracket", "edad", "categoria_edad"):
        for anim in todos:
            b_norm = normalizar(anim["bracket"]).strip().lower()
            if valor_norm == b_norm or valor_norm in b_norm or b_norm.startswith(valor_norm):
                filtrados.append(anim)
        titulo = f"Categoría de Edad: {valor}"

    elif tipo_norm in ("piramide", "piramide_edad"):
        for anim in todos:
            b_norm = normalizar(anim["piramide_banda"]).strip().lower()
            banda_match = (valor_norm in b_norm or b_norm in valor_norm or
                           ("< 1" in valor_norm and "< 1" in b_norm) or
                           ("1 - 2" in valor_norm and "1 - 2" in b_norm) or
                           ("2+" in valor_norm and "2+" in b_norm))
            if banda_match:
                if sexo_norm:
                    if sexo_norm.startswith("H") and anim["sexo"] == "Hembra":
                        filtrados.append(anim)
                    elif sexo_norm.startswith("M") and anim["sexo"] == "Macho":
                        filtrados.append(anim)
                else:
                    filtrados.append(anim)
        sexo_txt = "Hembras" if sexo_norm.startswith("H") else ("Machos" if sexo_norm.startswith("M") else "Hato")
        titulo = f"Pirámide: {sexo_txt} ({valor})"

    elif tipo_norm in ("potrero", "potreros"):
        for anim in todos:
            p_norm = normalizar(anim["potrero_nombre"]).strip().lower()
            if valor_norm in p_norm or p_norm in valor_norm:
                filtrados.append(anim)
        titulo = f"Potrero: {valor}"
    elif tipo_norm == "sin":
        # "Animales sin…": activos a los que les falta el dato `valor`.
        clave = str(valor or "").strip().lower()
        ids = ids_animales_sin(db, clave, hoy=hoy_date)
        filtrados = [anim for anim in todos if anim["id_animal"] in ids]
        titulo = f"Animales sin: {ETIQUETAS_ANIMALES_SIN.get(clave, valor)}"
    else:
        filtrados = todos
        titulo = "Animales Activos"

    resumen_cats: dict[str, int] = {}
    for anim in filtrados:
        cat_k = anim["categoria_sg"]
        resumen_cats[cat_k] = resumen_cats.get(cat_k, 0) + 1

    return {
        "ok": True,
        "tipo": tipo,
        "valor": valor,
        "titulo": titulo,
        "total": len(filtrados),
        "total_animales": len(filtrados),
        "resumen_categorias": resumen_cats,
        "animales": filtrados,
    }


def _vacas_ordeno_revisar(db: Database) -> list[dict]:
    """Vacas que la app cuenta en ordeño o a toda leche, para revisarlas en
    Leche y anotar "Ya está seca" / "A toda leche" a las que no se ordeñan.
    El estado ya no depende del potrero (engine/lactancia.py)."""
    try:
        try:
            from .control_lechero import vacas_para_control
        except ImportError:  # ejecución directa
            from src.engine.control_lechero import vacas_para_control  # type: ignore
        vacas = vacas_para_control(db)
        vacas.sort(key=lambda v: (v["pausada"], -(v["del_dias"] or 0)))
        return vacas
    except Exception:
        logger.error("vacas_ordeno_revisar fallo", exc_info=True)
        return []


def _control_lechero(db: Database) -> dict:
    """Vacas para el control lechero (AM + PM) y resumen del último control
    (ver engine/control_lechero.py)."""
    try:
        try:
            from .control_lechero import resumen_control, vacas_para_control
        except ImportError:  # ejecución directa
            from src.engine.control_lechero import resumen_control, vacas_para_control  # type: ignore
        return {"vacas": vacas_para_control(db), "resumen": resumen_control(db)}
    except Exception:
        logger.error("control_lechero fallo", exc_info=True)
        return {"vacas": [], "resumen": None}


DIAS_LITROS_VACA = 15


def datos_leche(db: Database) -> dict:
    """Leche: producción total diaria de la finca (tanque / recibos de quincena) +
    controles zootécnicos.

    Diseñado para el flujo real de finca donde la producción diaria se carga a partir
    de la digitalización o fotos de los recibos de leche (producción total del hato),
    sin mezclar controles individuales históricos obsoletos (2016-2018).
    """
    errores: dict[str, str] = {}
    # 1. Producción diaria del hato (Tanque / Recibos)
    # Si existen registros de la era moderna (>= 2024), aislamos estrictamente el ciclo productivo
    # activo para no mezclar controles individuales de 2016-2018 en la serie diaria.
    try:
        hay_modernos = db.query_one(
            "SELECT 1 FROM produccion_leche WHERE fecha >= '2024-01-01' LIMIT 1"
        )
        filtro_activo = "fecha >= '2024-01-01'" if hay_modernos else "1=1"

        filas_serie = db.query(f"""
            SELECT fecha, SUM(litros) AS litros, 
                   COUNT(id) AS n_registros,
                   MAX(notas) AS notas
            FROM produccion_leche
            WHERE litros IS NOT NULL AND litros > 0 AND {filtro_activo}
            GROUP BY fecha
            ORDER BY fecha ASC
        """)
        
        serie = []
        for r in filas_serie:
            try:
                l = round(float(r["litros"]), 1)
            except (TypeError, ValueError):
                continue
            serie.append({
                "fecha": r["fecha"],
                "litros": l,
                "notas": r["notas"] or None,
            })
    except Exception as e:
        logger.error("seccion serie_tanque fallo", exc_info=True)
        errores["serie_tanque"] = str(e)
        serie = []

    # 2. Métricas ejecutivas y KPIs de producción diaria
    total_litros = round(sum(r["litros"] for r in serie), 1)
    dias_count = len(serie)
    promedio_diario = round(total_litros / dias_count, 1) if dias_count else 0.0
    pico_max = max(serie, key=lambda r: r["litros"]) if serie else None
    piso_min = min(serie, key=lambda r: r["litros"]) if serie else None

    # Variación de cada día respecto al promedio para visualización instantánea
    for r in serie:
        diff = round(r["litros"] - promedio_diario, 1)
        pct = round((diff / promedio_diario) * 100, 1) if promedio_diario > 0 else 0.0
        r["diff_promedio"] = diff
        r["pct_promedio"] = pct

    # 1b. Vacas en ordeño vs realmente ordeñándose (para litros/vaca/día) --
    # el recibo de quincena solo trae el total de finca, así que el
    # "por vaca" es un promedio: litros del día ÷ vacas que se ordeñaron
    # ese día, no un pesaje individual real (ver Database.resumen_ordeno).
    try:
        resumen_ordeno = db.resumen_ordeno()
    except Exception as e:
        logger.error("seccion resumen_ordeno fallo", exc_info=True)
        errores["resumen_ordeno"] = str(e)
        resumen_ordeno = {"en_ordeno": 0, "en_pausa": 0, "ordenandose": 0}

    # Litros/vaca/día: solo con los litros de los últimos DIAS_LITROS_VACA días
    # (las vacas que se ordeñan hoy no son las de hace un año; antes se dividía
    # el promedio de toda la serie desde 2024 entre las vacas de hoy).
    ordenandose = resumen_ordeno.get("ordenandose") or 0
    # Los recibos de quincena llegan con atraso, así que la ventana se cuenta
    # hacia atrás desde el último día registrado, no desde hoy.
    recientes = []
    if serie:
        ult_f = to_date_safe(serie[-1]["fecha"])
        if ult_f:
            lim_reciente = (ult_f - timedelta(days=DIAS_LITROS_VACA - 1)).isoformat()
            recientes = [r for r in serie if str(r["fecha"])[:10] >= lim_reciente]
    promedio_reciente = round(sum(r["litros"] for r in recientes) / len(recientes), 1) if recientes else None
    litros_por_vaca_dia = (round(promedio_reciente / ordenandose, 1)
                           if (promedio_reciente is not None and ordenandose > 0) else None)

    resumen = {
        "total_litros": total_litros,
        "dias": dias_count,
        "promedio_diario": promedio_diario,
        "pico_max": pico_max,
        "piso_min": piso_min,
        "fecha_inicio": serie[0]["fecha"] if serie else None,
        "fecha_fin": serie[-1]["fecha"] if serie else None,
        "periodo_notas": serie[0].get("notas") if (serie and serie[0].get("notas")) else None,
        "litros_por_vaca_dia": litros_por_vaca_dia,
        "litros_por_vaca_dias": DIAS_LITROS_VACA,
        "promedio_diario_reciente": promedio_reciente,
        "promedio_reciente_hasta": serie[-1]["fecha"] if serie else None,
    }

    # 3. Controles individuales y ranking (solo si hay datos modernos con tag)
    try:
        controles_modernos = _filas_dict(db.query(
            """SELECT a.tag, l.fecha, l.litros FROM produccion_leche l
               JOIN animales a ON a.id_animal = l.animal_id
               WHERE l.animal_id IS NOT NULL AND l.fecha >= '2024-01-01'
               ORDER BY l.fecha DESC LIMIT 20"""
        ))
    except Exception as e:
        logger.error("seccion controles fallo", exc_info=True)
        errores["controles"] = str(e)
        controles_modernos = []

    try:
        ranking = _filas_dict(db.query(
            """SELECT a.tag, COUNT(l.id) AS controles, SUM(l.litros) AS total_litros,
                      MAX(l.fecha) AS ultima_fecha
               FROM produccion_leche l JOIN animales a ON a.id_animal = l.animal_id
               WHERE a.estado = 'ACTIVO' AND l.litros IS NOT NULL AND l.fecha >= '2024-01-01'
               GROUP BY a.id_animal, a.tag
               HAVING SUM(l.litros) > 0
               ORDER BY total_litros DESC LIMIT 8"""
        ))
        for r in ranking:
            try:
                r["total_litros"] = round(float(r["total_litros"]), 1)
            except (TypeError, ValueError):
                r["total_litros"] = 0
    except Exception as e:
        logger.error("seccion ranking_vacas fallo", exc_info=True)
        errores["ranking_vacas"] = str(e)
        ranking = []

    # 4. Fotos de recibos y planillas de quincena
    try:
        fotos_recibos = _filas_dict(db.query(
            """SELECT id, ruta, fecha, caption, notas
               FROM fotos
               WHERE caption LIKE 'Recibo Quincenal%' OR caption LIKE '%Recibo%Leche%'
               ORDER BY fecha DESC, id DESC LIMIT 12"""
        ))
    except Exception:
        logger.error("seccion fotos_recibos fallo", exc_info=True)
        fotos_recibos = []

    # 5. Conteo histórico informativo de SG 2016-2018
    try:
        hist_row = db.query_one(
            "SELECT COUNT(*) AS c FROM produccion_leche WHERE fecha < '2024-01-01'"
        )
        total_historico = int(hist_row["c"]) if hist_row else 0
    except Exception:
        total_historico = 0

    # 6. Análisis DEL (Días En Leche) y etapas de lactancia (Software Ganadero)
    del_resumen = {"promedio_del": 0, "total_vacas": 0, "etapas": []}
    try:
        # Solo vacas que se están ordeñando (o en pausa) según la regla única
        # de lactancia; antes entraban también las secas y subían el promedio.
        estados_del = _estados_lactancia(db)
        tramos_del_order = ["0-100 (Pico)", "101-200 (Meseta)", "201-340 (Descenso)", ">340 (Prolongada)"]
        conteo_del = {t: 0 for t in tramos_del_order}
        dias_del_total = 0
        n_del = 0
        for e_del in estados_del.values():
            if e_del.get("estado") not in ("EN_ORDENO", "PAUSADA"):
                continue
            d_del = e_del.get("del_dias")
            if d_del is None or d_del < 0:
                continue
            dias_del_total += d_del
            n_del += 1
            tr = tramo_del(d_del)
            if tr in conteo_del:
                conteo_del[tr] += 1

        etapas = []
        for t in tramos_del_order:
            cnt = conteo_del[t]
            pct = round((cnt / n_del) * 100, 1) if n_del > 0 else 0.0
            etapas.append({"etapa": t, "cantidad": cnt, "pct": pct})

        del_resumen = {
            "promedio_del": round(dias_del_total / n_del, 1) if n_del > 0 else 0,
            "total_vacas": n_del,
            "etapas": etapas,
        }
    except Exception as e:
        logger.error("seccion analisis_del fallo", exc_info=True)
        errores["analisis_del"] = str(e)

    out: dict[str, Any] = {
        "serie_tanque": serie,
        "resumen": resumen,
        "resumen_ordeno": resumen_ordeno,
        "ordeno_revisar": _vacas_ordeno_revisar(db),
        "control_lechero": _control_lechero(db),
        "tareas": datos_lista_trabajo(db),
        "controles": controles_modernos,
        "ranking_vacas": ranking,
        "fotos_recibos": fotos_recibos,
        "total_historico_sg": total_historico,
        "analisis_del": del_resumen,
    }
    if errores:
        out["errores"] = errores
    return out


CATEGORIAS_FINANZAS = {
    "INGRESO": list(CATEGORIAS_INGRESO),
    "EGRESO": list(CATEGORIAS_EGRESO),
}


def datos_finanzas(db: Database, desde: Optional[str] = None, hasta: Optional[str] = None) -> dict:
    """Libro de Ingresos/Egresos + resumen de Utilidad. La venta/compra de
    animales no vive en `finanzas` (ya está en `movimientos` con su precio);
    `resumen_finanzas` la suma desde allá para no duplicar el dato."""
    hoy = date.today()
    desde = desde or date(hoy.year, 1, 1).isoformat()
    hasta = hasta or date(hoy.year, 12, 31).isoformat()

    errores: dict[str, str] = {}
    resumen: dict[str, Any] = {"total_ingresos": 0.0, "total_egresos": 0.0, "utilidad": 0.0, "categorias": []}
    try:
        resumen = db.resumen_finanzas(desde, hasta)
    except Exception as e:
        logger.error("seccion resumen_finanzas fallo", exc_info=True)
        errores["resumen"] = str(e)

    try:
        recientes = _filas_dict(db.query(
            """SELECT f.id, f.fecha, f.tipo, f.categoria, f.concepto, f.monto, f.litros,
                      f.contraparte, f.foto_ruta, f.notas, a.tag AS animal_tag, p.nombre AS potrero_nombre
               FROM finanzas f
               LEFT JOIN animales a ON a.id_animal = f.animal_id
               LEFT JOIN potreros p ON p.id = f.potrero_id
               WHERE f.fecha >= ? AND f.fecha <= ?
               ORDER BY f.fecha DESC, f.id DESC LIMIT 60""",
            (desde, hasta),
        ))
    except Exception as e:
        logger.error("seccion finanzas_recientes fallo", exc_info=True)
        errores["recientes"] = str(e)
        recientes = []

    try:
        ventas_compras = _filas_dict(db.query(
            """SELECT m.id, m.fecha, UPPER(m.tipo_movimiento) AS tipo_movimiento,
                      m.precio, m.procedencia_destino, m.notas, a.tag AS animal_tag
               FROM movimientos m JOIN animales a ON a.id_animal = m.animal_id
               WHERE m.fecha >= ? AND m.fecha <= ? AND m.precio IS NOT NULL AND m.precio > 0
               ORDER BY m.fecha DESC, m.id DESC LIMIT 60""",
            (desde, hasta),
        ))
    except Exception as e:
        logger.error("seccion finanzas_ventas_compras fallo", exc_info=True)
        errores["ventas_compras"] = str(e)
        ventas_compras = []

    try:
        kpis = db.kpis_financieros(desde, hasta)
    except Exception as e:
        logger.error("seccion kpis_financieros fallo", exc_info=True)
        errores["kpis"] = str(e)
        kpis = None

    out: dict[str, Any] = {
        "desde": desde, "hasta": hasta,
        "resumen": resumen,
        "recientes": recientes,
        "ventas_compras": ventas_compras,
        "categorias_disponibles": CATEGORIAS_FINANZAS,
        "kpis": kpis,
    }
    if errores:
        out["errores"] = errores
    return out


def to_date_safe(v) -> Optional[date]:
    """Convierte fecha ISO/texto a date sin lanzar (None si no puede)."""
    if v is None:
        return None
    try:
        from ..utils import to_date
        return to_date(str(v)[:10])
    except Exception:
        try:
            from src.utils import to_date
            return to_date(str(v)[:10])
        except Exception:
            return None


def _cria_al_pie(f: dict) -> Optional[str]:
    """Arete de la cría activa sin destetar de esta vaca (de acciones_manga)."""
    d = (f.get("acciones_manga") or {}).get("destete") or {}
    if d.get("cria") and d.get("vaca") == f.get("tag"):
        return str(d["cria"])
    return None


def calcular_estados_zootecnicos(f: dict) -> dict:
    """Calcula con rigor zootécnico el estado fisiológico y reproductivo del animal."""
    hoy = date.today()
    sexo = str(f.get("sexo") or "").strip().lower()
    es_hembra = sexo.startswith("h") or sexo.startswith("f")
    es_macho = bool(sexo.startswith("m") or sexo in ("macho", "toro", "ternero", "novillo"))
    edad_dias = f.get("edad_dias")
    tag = str(f.get("tag") or "").strip()
    notas = str(f.get("notas") or "")
    nombre = str(f.get("nombre") or "")
    txt_info = f"{tag} {nombre} {notas}".upper()

    # 1. Estado Fisiológico / Productivo
    cod_fisio = "ADULTO"
    titulo_fisio = "Adulto"
    badge_fisio = "Adulto"
    color_fisio = "gris"
    icono_fisio = "cow"
    detalle_fisio = ""

    es_toro = bool(
        re.match(r"^T\d+", tag, re.IGNORECASE)
        or re.search(r"\b(?:TORO|REPRODUCTOR|PADRON)\b", txt_info)
    )

    if es_macho:
        if es_toro:
            cod_fisio = "TORO"
            titulo_fisio = "Toro Reproductor"
            badge_fisio = "Toro Reproductor"
            color_fisio = "azul"
            icono_fisio = "bull"
            detalle_fisio = "Reproductor de la finca"
        elif edad_dias is not None and edad_dias < 365:
            cod_fisio = "CRIA_MACHO"
            titulo_fisio = "Cría (Ternero)"
            badge_fisio = "Cría (Ternero)"
            color_fisio = "verde"
            icono_fisio = "calf"
            detalle_fisio = f"Lactante / Levante inicial ({f.get('edad_str') or ''})"
        elif edad_dias is not None and edad_dias < 730:
            cod_fisio = "NOVILLO_LEVANTE"
            titulo_fisio = "Novillo de levante"
            badge_fisio = "Novillo levante"
            color_fisio = "ambar"
            icono_fisio = "cow"
            detalle_fisio = f"En desarrollo ({f.get('edad_str') or ''})"
        else:
            cod_fisio = "NOVILLO"
            titulo_fisio = "Novillo / Macho"
            badge_fisio = "Novillo"
            color_fisio = "gris"
            icono_fisio = "cow"
            detalle_fisio = f"Macho ({f.get('edad_str') or ''})"

    elif es_hembra:
        lactancia = f.get("lactancia") or {}
        ult_parto = f.get("ultimo_parto") or {}
        # Con aviso_datos el único parto es imposible (anotado en una ternera):
        # no la convierte en vaca.
        tiene_partos = bool(ult_parto and ult_parto.get("fecha")) or (bool(f.get("partos")) and not f.get("aviso_datos"))
        del_dias = lactancia.get("del_dias")

        if edad_dias is not None and edad_dias < 365 and not tiene_partos:
            cod_fisio = "CRIA_HEMBRA"
            titulo_fisio = "Cría (Ternera)"
            badge_fisio = "Cría (Ternera)"
            color_fisio = "verde"
            icono_fisio = "calf"
            detalle_fisio = f"Lactante al pie ({f.get('edad_str') or ''})"
        elif edad_dias is not None and edad_dias < 730 and not tiene_partos:
            cod_fisio = "NOVILLA_LEVANTE"
            titulo_fisio = "Novilla de levante"
            badge_fisio = "Novilla levante"
            color_fisio = "ambar"
            icono_fisio = "cow"
            detalle_fisio = f"En desarrollo ({f.get('edad_str') or ''})"
        elif not tiene_partos:
            # Sin parto anotado nunca es vaca seca ni en ordeño: sigue siendo
            # novilla aunque pase de 3 años (Jaime 2026-12-28, N077).
            cod_fisio = "NOVILLA_VIENTRE"
            titulo_fisio = "Novilla de vientre"
            badge_fisio = "Novilla vientre"
            color_fisio = "purpura"
            icono_fisio = "cow"
            if edad_dias is not None and edad_dias >= 1095:
                detalle_fisio = (f"Nunca ha parido ({f.get('edad_str') or ''}): revise si está preñada "
                                 "o si tiene algún problema para cargar")
            elif edad_dias is None:
                detalle_fisio = "Sin partos anotados"
            else:
                detalle_fisio = "Apta para primer servicio / IA"
        else:
            # Vaca Adulta
            if lactancia.get("estado") == "En ordeño" and lactancia.get("en_pausa"):
                cod_fisio = "VACA_ORDENO"
                titulo_fisio = "A toda leche (no se ordeña)"
                badge_fisio = "A toda leche"
                color_fisio = "verde"
                icono_fisio = "calf"
                desde = str(lactancia.get("pausa_fecha_inicio") or "")[:10]
                detalle_fisio = (f"A toda leche desde {desde}" if desde else "A toda leche") + (
                    f": {lactancia.get('pausa_motivo')}" if lactancia.get("pausa_motivo") else "") + \
                    (f" · {del_dias} días en leche" if del_dias is not None else "")
            elif lactancia.get("estado") == "En ordeño":
                cod_fisio = "VACA_ORDENO"
                titulo_fisio = "Vaca en Ordeño"
                badge_fisio = f"En Ordeño ({del_dias} DEL)" if del_dias is not None else "En Ordeño"
                color_fisio = "verde"
                icono_fisio = "milk"
                f_p = ult_parto.get("fecha")
                detalle_fisio = f"Lactancia activa: {del_dias} Días En Leche (parto: {f_p})" if f_p else "Lactancia activa"
            elif lactancia.get("estado") == "Seca":
                cod_fisio = "VACA_SECA"
                color_fisio = "ambar"
                icono_fisio = "grass"
                f_sec = lactancia.get("fecha_secado")
                if lactancia.get("estado_confirmado") and f_sec:
                    titulo_fisio = "Vaca Seca"
                    badge_fisio = "Vaca Seca"
                    detalle_fisio = f"Secada el {f_sec}"
                else:
                    # Sin secado anotado y muchos días de parida: la app lo
                    # SUPONE (engine/lactancia.py). Decirlo, no afirmarlo.
                    titulo_fisio = "Seca (calculado, sin secado anotado)"
                    badge_fisio = "Seca (calculado)"
                    detalle_fisio = (f"Lleva {del_dias} días de parida sin secado anotado: se supone seca."
                                     if del_dias is not None else "No tiene secado anotado.")
                    cria = _cria_al_pie(f)
                    if cria:
                        detalle_fisio += (f" Tiene su cría {cria} sin destetar: si está con ella y no se ordeña, "
                                          "márquela «A toda leche» en la pestaña Leche de esta ficha.")
            else:
                pot_nom = str(f.get("potrero") or "").upper()
                if re.search(r"ORDE[NÑ]O|PARIDA", pot_nom):
                    cod_fisio = "VACA_ORDENO"
                    titulo_fisio = "Vaca en Ordeño"
                    badge_fisio = "En Ordeño"
                    color_fisio = "verde"
                    icono_fisio = "milk"
                    detalle_fisio = "En lote de ordeño activo"
                else:
                    cod_fisio = "VACA_SECA"
                    titulo_fisio = "Seca (calculado, sin secado anotado)"
                    badge_fisio = "Seca (calculado)"
                    color_fisio = "ambar"
                    icono_fisio = "grass"
                    detalle_fisio = "No tiene parto ni secado anotados para saber si se ordeña."

    # 2. Estado Reproductivo (Ciclo Vigente)
    cod_repro = "SIN_DATOS"
    titulo_repro = "Sin datos reproductivos"
    badge_repro = "Sin datos"
    color_repro = "gris"
    dias_abiertos = None
    dias_gestacion = None
    fep_iso = None
    alerta_repro = None
    detalle_repro = ""

    if es_hembra:
        ult_parto = f.get("ultimo_parto")
        f_parto_d = to_date_safe(ult_parto["fecha"]) if ult_parto and ult_parto.get("fecha") else None

        # Servicios y diagnósticos del ciclo VIGENTE (posteriores al último parto)
        servicios_ciclo = []
        for s in f.get("servicios") or []:
            f_s = to_date_safe(s.get("fecha"))
            if f_s and (not f_parto_d or f_s >= f_parto_d):
                servicios_ciclo.append(s)

        diag_ciclo = []
        for d in f.get("diagnosticos") or []:
            f_d = to_date_safe(d.get("fecha"))
            if f_d and (not f_parto_d or f_d >= f_parto_d):
                diag_ciclo.append(d)

        ult_serv_ciclo = servicios_ciclo[0] if servicios_ciclo else None
        ult_diag_ciclo = diag_ciclo[0] if diag_ciclo else None

        if f_parto_d:
            dias_abiertos = max(0, (hoy - f_parto_d).days)

        # ¿Está confirmada preñada en este ciclo?
        es_prenada = False
        if ult_diag_ciclo and str(ult_diag_ciclo.get("resultado") or "").upper() in ("PREÑADA", "PREGNANT", "POSITIVO"):
            es_prenada = True
        elif ult_serv_ciclo and str(ult_serv_ciclo.get("estado") or "").upper() in ("CONFIRMADA", "PREÑADA"):
            es_prenada = True

        if es_prenada:
            cod_repro = "PREÑADA"
            f_serv_d = to_date_safe(ult_serv_ciclo.get("fecha")) if ult_serv_ciclo else None
            fep_iso = str(ult_serv_ciclo["fep_calculada"])[:10] if ult_serv_ciclo and ult_serv_ciclo.get("fep_calculada") else None
            if f_serv_d:
                dias_gestacion = max(0, (hoy - f_serv_d).days)
            elif ult_diag_ciclo and ult_diag_ciclo.get("dias_gestacion"):
                # Sin servicio anotado: los días que dijo el palpador ese día
                # más los transcurridos desde la palpación (no quedarse fijos).
                f_diag_d = to_date_safe(ult_diag_ciclo.get("fecha"))
                try:
                    dias_gestacion = int(ult_diag_ciclo["dias_gestacion"])
                except (TypeError, ValueError):
                    dias_gestacion = None
                if dias_gestacion is not None and f_diag_d:
                    dias_gestacion += max(0, (hoy - f_diag_d).days)
                    if not fep_iso:
                        fep_iso = (hoy + timedelta(days=GESTACION_DIAS - dias_gestacion)).isoformat()

            meses_gest = round(dias_gestacion / 30.4, 1) if dias_gestacion is not None else None
            gest_txt = f" · {dias_gestacion} d gestación (~{meses_gest} m)" if dias_gestacion is not None else ""
            fep_txt = f" (FEP: {fep_iso})" if fep_iso else ""

            titulo_repro = f"Preñada / Gestante{fep_txt}{gest_txt}"
            badge_repro = f"Preñada ({dias_gestacion}d)" if dias_gestacion else "Preñada"
            color_repro = "verde"
            detalle_repro = f"Gestación confirmada. FEP estimada: {fep_iso or 'S/D'}{gest_txt}"

            if fep_iso:
                f_fep = to_date_safe(fep_iso)
                if f_fep:
                    dias_para_parto = (f_fep - hoy).days
                    if 0 < dias_para_parto <= 60 and cod_fisio == "VACA_ORDENO":
                        alerta_repro = f"⚠️ Próxima al parto ({dias_para_parto} días restantes). Programar SECADO."

        elif ult_serv_ciclo:
            f_serv_d = to_date_safe(ult_serv_ciclo.get("fecha"))
            dias_post_serv = (hoy - f_serv_d).days if f_serv_d else 0
            fep_iso = str(ult_serv_ciclo["fep_calculada"])[:10] if ult_serv_ciclo.get("fep_calculada") else None
            toro_txt = f" con {ult_serv_ciclo.get('toro_pajilla')}" if ult_serv_ciclo.get("toro_pajilla") else ""

            f_diag_d = to_date_safe(ult_diag_ciclo.get("fecha")) if ult_diag_ciclo else None
            if ult_diag_ciclo and f_diag_d and f_serv_d and f_diag_d >= f_serv_d and str(ult_diag_ciclo.get("resultado") or "").upper() in ("VACIA", "VACÍA", "NEGATIVO"):
                cod_repro = "VACIA_PALPADA"
                titulo_repro = f"Vacía (Palpada negativa el {f_diag_d})"
                badge_repro = "Vacía (Palpada)"
                color_repro = "rojo"
                detalle_repro = f"Diagnóstico de gestación negativo ({f_diag_d}). Requiere servicio en próximo celo."
                alerta_repro = "⚠️ Palpación negativa: observar celo para reinseminar."
            else:
                cod_repro = "SERVIDA_SIN_PALPAR"
                fep_txt = f" · FEP: {fep_iso}" if fep_iso else ""
                titulo_repro = f"Servida / Sin palpar ({dias_post_serv} días post-servicio{toro_txt}){fep_txt}"
                badge_repro = f"Servida ({dias_post_serv}d sin palpar)"
                color_repro = "ambar"
                detalle_repro = f"Servicio / IA el {f_serv_d}{toro_txt}. FEP estimada: {fep_iso or 'S/D'}."

                if dias_post_serv >= 60:
                    alerta_repro = f"⚠️ Palpación pendiente ({dias_post_serv} días post-servicio, >60d)."
                elif dias_post_serv >= 35:
                    alerta_repro = f"⚠️ Ecografía pendiente ({dias_post_serv} días post-servicio, >35d)."

        elif f_parto_d:
            cod_repro = "VACIA_SIN_PALPAR"
            titulo_repro = f"Vacía / Abierta ({dias_abiertos} días post-parto)"
            badge_repro = f"Vacía ({dias_abiertos}d abiertos)"
            color_repro = "gris"
            detalle_repro = f"Último parto el {f_parto_d}. Lleva {dias_abiertos} días abiertos sin nuevo servicio."

            if dias_abiertos > 150:
                color_repro = "rojo"
                alerta_repro = f"⚠️ Días abiertos críticos ({dias_abiertos} días post-parto > 150d). Revisar condición ovárica."
            elif dias_abiertos > 90:
                color_repro = "ambar"
                alerta_repro = f"⚠️ Días abiertos elevados ({dias_abiertos} días > 90d). Programar servicio pronto."

        elif cod_fisio == "NOVILLA_VIENTRE":
            cod_repro = "NOVILLA_APTA"
            titulo_repro = "Novilla apta para primer servicio"
            badge_repro = "Apta para servicio"
            color_repro = "purpura"
            detalle_repro = "Edad y desarrollo adecuados para inseminación o monta."
        elif edad_dias is not None and edad_dias >= 1095:
            cod_repro = "VACIA_SIN_PALPAR"
            titulo_repro = "Vaca Vacía / Sin palpar"
            badge_repro = "Vacía (Sin palpar)"
            color_repro = "gris"
            detalle_repro = "Vaca adulta sin servicio ni diagnóstico de preñez reciente registrado."
        else:
            cod_repro = "CRECIMIENTO"
            titulo_repro = "En crecimiento / Levante"
            badge_repro = "En crecimiento"
            color_repro = "gris"
            detalle_repro = "Hembra joven en etapa de desarrollo antes de edad reproductiva."

    elif es_macho:
        if es_toro:
            cod_repro = "TORO_REPRODUCTOR"
            titulo_repro = "Toro reproductor activo"
            badge_repro = "Toro Reproductor"
            color_repro = "azul"
            detalle_repro = "Reproductor"
        else:
            cod_repro = "MACHO_ACTIVO"
            titulo_repro = "Macho en desarrollo / ceba"
            badge_repro = "Macho"
            color_repro = "gris"
            detalle_repro = "Macho no reproductor."

    return {
        "fisiologico": {
            "codigo": cod_fisio,
            "titulo": titulo_fisio,
            "badge": badge_fisio,
            "color": color_fisio,
            "icono": icono_fisio,
            "detalle": detalle_fisio,
        },
        "reproductivo": {
            "codigo": cod_repro,
            "titulo": titulo_repro,
            "badge": badge_repro,
            "color": color_repro,
            "dias_abiertos": dias_abiertos,
            "dias_gestacion": dias_gestacion,
            "fep": fep_iso,
            "alerta": alerta_repro,
            "detalle": detalle_repro,
        }
    }


# Tope de edad para ofrecer "Destete" en la ficha: una cría puede pasar del
# año al pie si la madre no se preña, pero un animal de 2 años sin destete
# registrado es un dato viejo incompleto, no una cría por destetar.
_EDAD_MAX_DESTETE_DIAS = 730


def _acciones_manga_secado_destete(db: Database, aid: int, an: dict, madre_info,
                                   edad_dias, ultimo_parto) -> dict:
    """Qué botones de Secado / Destete mostrar en "Acciones rápidas" de la
    ficha (Jaime, 2026-11-28).

    - ``secar``: vaca activa que ya parió y no se ha secado desde ese parto.
    - ``destete``: {"vaca", "cria"} para abrir Registrar > Destete prellenado.
      En la vaca: su cría activa sin destetar. En la cría: ella misma, si no
      tiene destete y es la cría sin destetar más reciente de su madre.
    """
    out: dict[str, Any] = {"secar": False, "destete": None}
    if str(an.get("estado") or "").upper() != "ACTIVO":
        return out
    es_hembra = str(an.get("sexo") or "").strip().lower().startswith("h")
    hoy = date.today()

    def _edad(fecha) -> Optional[int]:
        try:
            return (hoy - date.fromisoformat(str(fecha or "")[:10])).days
        except ValueError:
            return None

    if es_hembra and ultimo_parto and ultimo_parto.get("fecha"):
        out["secar"] = not db.vaca_ya_secada(an["tag"])
    if es_hembra:
        cria = db.cria_activa_de_madre(an["tag"])
        if cria:
            e = _edad(cria.get("fecha_nacimiento"))
            if e is not None and e <= _EDAD_MAX_DESTETE_DIAS:
                out["destete"] = {"vaca": an["tag"], "cria": cria["tag"]}
    if out["destete"] is None and madre_info and madre_info.get("tag") \
            and edad_dias is not None and edad_dias <= _EDAD_MAX_DESTETE_DIAS \
            and not db.query_one("SELECT 1 FROM destetes WHERE animal_id = ? LIMIT 1", (aid,)):
        cria_madre = db.cria_activa_de_madre(madre_info["tag"])
        if cria_madre and cria_madre.get("tag") == an["tag"]:
            out["destete"] = {"vaca": madre_info["tag"], "cria": an["tag"]}
    return out


def datos_ficha_animal(db: Database, tag: str) -> dict:
    """Ficha animal: header + historial resumido + QR payload (abre /ficha/<tag>)."""
    errores: dict[str, str] = {}
    t = str(tag or "").strip()
    try:
        aid = db.resolve_animal(t)
    except Exception as e:
        logger.error("seccion ficha resolve_animal fallo", exc_info=True)
        errores["resolve"] = str(e)
        aid = None
    if aid is None:
        out: dict[str, Any] = {"existe": False, "tag": t}
        if errores:
            out["errores"] = errores
        return out
    raw_an = db.get_animal(aid)
    an = dict(raw_an) if raw_an else {}
    base: dict[str, Any] = {"existe": True, "tag": an["tag"], "nombre": an["nombre"],
            "sexo": an["sexo"], "raza": an["raza"],
            "fecha_nacimiento": an["fecha_nacimiento"], "estado": an["estado"],
            "hierro": an.get("hierro"), "chip": an.get("chip"), "color": an.get("color"),
            "notas": an.get("notas"),
            "para_descarte": bool(an.get("para_descarte")),
            "descarte_motivo": an.get("descarte_motivo"),
            "descarte_fecha": an.get("descarte_fecha"),
            "cuartos_funcionales": an.get("cuartos_funcionales"),
            "qr_payload": f"JA://animal/{an['tag']}", "qr_url": f"/ficha/{an['tag']}"}
    try:
        base["composicion_racial"] = db.obtener_composicion_racial(aid)
    except Exception as e:
        logger.error("seccion composicion_racial fallo", exc_info=True)
        errores["composicion_racial"] = str(e)
        base["composicion_racial"] = []
    try:
        base["ultimo_parto"] = dict(db.ultimo_parto(aid)) if db.ultimo_parto(aid) else None
        # Parto con la vaca de < 15 meses: error de registro. No la convierte
        # en vaca parida; se avisa en la ficha para corregirlo.
        try:
            from .lactancia import EDAD_MIN_PARTO_DIAS, parto_imposible
        except ImportError:  # ejecución directa
            from src.engine.lactancia import EDAD_MIN_PARTO_DIAS, parto_imposible  # type: ignore
        up = base["ultimo_parto"]
        if up and parto_imposible(an["fecha_nacimiento"], up.get("fecha")):
            edad_m = round((to_date_safe(up["fecha"]) - to_date_safe(an["fecha_nacimiento"])).days / 30.44, 1)
            madre = db.query_one("SELECT m.tag FROM animales a JOIN animales m ON m.id_animal = a.madre_id "
                                 "WHERE a.id_animal = ?", (aid,))
            base["aviso_datos"] = (
                f"Hay un parto registrado el {up['fecha']} cuando este animal tenía {edad_m} meses "
                f"(mínimo {EDAD_MIN_PARTO_DIAS // 30} meses). Seguramente es el parto de "
                + (f"la madre ({madre['tag']})" if madre else "otra vaca")
                + ". Revíselo en la pestaña Reproducción y elimínelo o páselo a la vaca correcta.")
            base["ultimo_parto"] = None
    except Exception as e:
        logger.error("seccion ultimo_parto fallo", exc_info=True)
        errores["ultimo_parto"] = str(e)
        base["ultimo_parto"] = None
    try:
        try:
            from .calidad_datos import problemas_de_animal
        except ImportError:  # ejecución directa
            from src.engine.calidad_datos import problemas_de_animal  # type: ignore
        # El parto en ternera ya lo explica aviso_datos (arriba) con más detalle.
        base["avisos_datos"] = [p["titulo"] + ": " + p["detalle"] for p in problemas_de_animal(db, aid)
                                if not (p["tipo"] == "parto_en_ternera" and base.get("aviso_datos"))]
    except Exception as e:
        logger.error("seccion avisos_datos fallo", exc_info=True)
        errores["avisos_datos"] = str(e)
        base["avisos_datos"] = []
    try:
        base["ultimo_servicio"] = dict(db.ultimo_servicio(aid)) if db.ultimo_servicio(aid) else None
    except Exception as e:
        logger.error("seccion ultimo_servicio fallo", exc_info=True)
        errores["ultimo_servicio"] = str(e)
        base["ultimo_servicio"] = None
    try:
        base["pesajes"] = _filas_dict(db.query(
            "SELECT id, fecha, peso_kg, gmd_calculada FROM pesajes WHERE animal_id = ? "
            "ORDER BY fecha DESC LIMIT 15", (aid,)))
    except Exception as e:
        logger.error("seccion pesajes fallo", exc_info=True)
        errores["pesajes"] = str(e)
        base["pesajes"] = []
    try:
        base["tratamientos"] = _filas_dict(db.query(
            "SELECT id, fecha, producto, dosis, fecha_fin_retiro_leche, fecha_fin_retiro_carne "
            "FROM tratamientos WHERE animal_id = ? ORDER BY fecha DESC LIMIT 15", (aid,)))
    except Exception as e:
        logger.error("seccion tratamientos fallo", exc_info=True)
        errores["tratamientos"] = str(e)
        base["tratamientos"] = []
    try:
        # La primera es la principal. Hasta 12: los cuatro lados de la
        # galería más las fotos anteriores.
        fotos = db.fotos_de(aid, limit=12)
        base["fotos"] = [
            {"id": f["id"], "fecha": f["fecha"], "caption": f["caption"],
             "vista": _col(f, "vista"), "principal": _col(f, "principal") == 1,
             "url": f"/media/{_ruta_relativa_media(f['ruta'])}" if f["ruta"] else None}
            for f in fotos
        ]
    except Exception as e:
        logger.error("seccion fotos fallo", exc_info=True)
        errores["fotos"] = str(e)
        base["fotos"] = []
    # --- WS-X4: secciones enriquecidas de la ficha (reproducción + leche) ---
    es_hembra = str(an["sexo"] or "").lower().startswith("h") or str(an["sexo"] or "").lower().startswith("f")
    try:
        base["partos"] = _filas_dict(db.query(
            """SELECT p.id, p.fecha, p.sexo_cria, p.estado_cria, p.peso_nacimiento, c.tag AS cria_tag
               FROM partos p LEFT JOIN animales c ON c.id_animal = p.id_cria
               WHERE p.vaca_id = ? AND (p.id_cria IS NULL OR p.id_cria != ?)
               ORDER BY p.fecha DESC LIMIT 15""", (aid, aid)))
    except Exception as e:
        logger.error("seccion partos fallo", exc_info=True)
        errores["partos"] = str(e)
        base["partos"] = []
    try:
        base["servicios"] = _filas_dict(db.query(
            """SELECT id, fecha, tipo_servicio, toro_pajilla, inseminador, fep_calculada, estado
               FROM servicios WHERE vaca_id = ? ORDER BY fecha DESC, id DESC LIMIT 15""", (aid,)))
    except Exception as e:
        logger.error("seccion servicios fallo", exc_info=True)
        errores["servicios"] = str(e)
        base["servicios"] = []
    try:
        base["diagnosticos"] = _filas_dict(db.query(
            """SELECT id, fecha, resultado, dias_gestacion, metodo, hallazgo, detalle, toro_pajuela, responsable
               FROM diagnosticos_gestacion
               WHERE vaca_id = ? ORDER BY fecha DESC, id DESC LIMIT 10""", (aid,)))
    except Exception as e:
        logger.error("seccion diagnosticos fallo", exc_info=True)
        errores["diagnosticos"] = str(e)
        base["diagnosticos"] = []
    lactancia: Optional[dict[str, Any]] = None
    try:
        # Misma regla que la lista "Secar" y el recibo de leche (engine/lactancia.py):
        # secado registrado > lote de ordeño > (sin lote conocido) días en leche.
        try:
            from .lactancia import estados_lactancia
        except ImportError:  # ejecución directa
            from src.engine.lactancia import estados_lactancia  # type: ignore
        lac = estados_lactancia(db).get(aid) if es_hembra else None
        if lac:
            lactancia = {
                "del_dias": lac["del_dias"],
                "estado": "Seca" if lac["estado"] == "SECA" else "En ordeño",
                "estado_confirmado": lac["confirmado"],
                "fecha_parto": lac["fecha_parto"],
                "motivo": lac["motivo"],
            }
            if lac["fecha_secado"]:
                lactancia["fecha_secado"] = lac["fecha_secado"]
            if lactancia["estado"] == "En ordeño":
                pausa = db.pausa_ordeno_abierta(aid) if lac["estado"] == "PAUSADA" else None
                lactancia["en_pausa"] = bool(pausa)
                if pausa:
                    lactancia["pausa_fecha_inicio"] = pausa["fecha_inicio"]
                    lactancia["pausa_motivo"] = pausa["motivo"]
    except Exception as e:
        logger.error("seccion lactancia fallo", exc_info=True)
        errores["lactancia"] = str(e)
    base["lactancia"] = lactancia
    try:
        base["controles_leche"] = _filas_dict(db.query(
            "SELECT fecha, litros FROM produccion_leche WHERE animal_id = ? "
            "ORDER BY fecha DESC, id DESC LIMIT 8", (aid,)))
    except Exception as e:
        logger.error("seccion controles_leche fallo", exc_info=True)
        errores["controles_leche"] = str(e)
        base["controles_leche"] = []

    # --- Secciones enriquecidas para Ficha Zootécnica y Tarjeta QR ---
    hoy_date = date.today()
    hoy_iso = hoy_date.isoformat()

    # 1. Potrero actual
    potrero_nom = "Sin potrero asignado"
    if an.get("potrero_id"):
        try:
            p_row = db.query_one("SELECT id, nombre, codigo FROM potreros WHERE id = ?", (an["potrero_id"],))
            if p_row:
                potrero_nom = p_row["nombre"] or p_row["codigo"] or f"Potrero #{an['potrero_id']}"
        except Exception as e:
            logger.error("seccion potrero fallo", exc_info=True)
            errores["potrero"] = str(e)
    base["potrero"] = potrero_nom
    base["potrero_id"] = an.get("potrero_id")

    # 2. Genealogía y Trazabilidad (3G)
    def _info_ancestro(animal_id: Optional[int]) -> Optional[dict[str, Any]]:
        if not animal_id:
            return None
        try:
            row = db.query_one(
                "SELECT id_animal, tag, nombre, raza, sexo, padre_id, madre_id, estado, hierro "
                "FROM animales WHERE id_animal = ?", (animal_id,)
            )
            if not row:
                return None
            return {
                "id_animal": row["id_animal"],
                "tag": row["tag"],
                "nombre": row["nombre"],
                "raza": row["raza"] or "S/D",
                "sexo": row["sexo"] or "S/D",
                "padre_id": row["padre_id"],
                "madre_id": row["madre_id"],
                "estado": row["estado"],
                "hierro": row["hierro"] if "hierro" in row.keys() else None,
            }
        except Exception:
            return None

    padre_info = _info_ancestro(an.get("padre_id"))
    madre_info = _info_ancestro(an.get("madre_id"))
    base["padre"] = padre_info
    base["madre"] = madre_info

    # Abuelos Paternos y Maternos
    p_abuelo_pat = _info_ancestro(padre_info["padre_id"]) if padre_info else None
    p_abuela_pat = _info_ancestro(padre_info["madre_id"]) if padre_info else None
    m_abuelo_mat = _info_ancestro(madre_info["padre_id"]) if madre_info else None
    m_abuela_mat = _info_ancestro(madre_info["madre_id"]) if madre_info else None

    # Bisabuelos (3G) si están registrados
    p_bisabuelo_pp = _info_ancestro(p_abuelo_pat["padre_id"]) if p_abuelo_pat else None
    p_bisabuela_pp = _info_ancestro(p_abuelo_pat["madre_id"]) if p_abuelo_pat else None
    p_bisabuelo_pm = _info_ancestro(p_abuela_pat["padre_id"]) if p_abuela_pat else None
    p_bisabuela_pm = _info_ancestro(p_abuela_pat["madre_id"]) if p_abuela_pat else None

    m_bisabuelo_mp = _info_ancestro(m_abuelo_mat["padre_id"]) if m_abuelo_mat else None
    m_bisabuela_mp = _info_ancestro(m_abuelo_mat["madre_id"]) if m_abuelo_mat else None
    m_bisabuelo_mm = _info_ancestro(m_abuela_mat["padre_id"]) if m_abuelo_mat else None
    m_bisabuela_mm = _info_ancestro(m_abuela_mat["madre_id"]) if m_abuela_mat else None

    # Crías registradas (tanto si es hembra - madre, como si es macho - padre)
    crias_list: list[dict[str, Any]] = []
    try:
        crias_rows = db.query(
            """
            SELECT a.id_animal, a.tag, a.nombre, a.sexo, a.raza, a.fecha_nacimiento, a.estado, a.hierro,
                   p.id AS parto_id, p.fecha AS fecha_parto, p.peso_nacimiento, p.estado_cria
            FROM animales a
            LEFT JOIN partos p ON p.id_cria = a.id_animal
            WHERE a.madre_id = ? OR a.padre_id = ?
               OR (p.vaca_id = ? AND a.id_animal IS NOT NULL)
            GROUP BY a.id_animal
            ORDER BY COALESCE(p.fecha, a.fecha_nacimiento) DESC, a.id_animal DESC
            """,
            (aid, aid, aid),
        )
        crias_list = _filas_dict(crias_rows)

        # Partos sin cría registrada formalmente en animales
        partos_sin_cria = db.query(
            """
            SELECT p.id AS parto_id, NULL AS id_animal, 'Sin arete' AS tag, NULL AS nombre, p.sexo_cria AS sexo,
                   NULL AS raza, p.fecha AS fecha_nacimiento,
                   CASE WHEN UPPER(COALESCE(p.estado_cria, '')) = 'MUERTO' THEN 'MUERTO' ELSE 'ACTIVO' END AS estado,
                   p.fecha AS fecha_parto, p.peso_nacimiento, p.estado_cria
            FROM partos p
            WHERE p.vaca_id = ? AND p.id_cria IS NULL
            ORDER BY p.fecha DESC
            """,
            (aid,),
        )
        for pc in partos_sin_cria:
            crias_list.append(dict(pc))
    except Exception as e:
        logger.error("seccion crias genealogia fallo", exc_info=True)
        errores["crias_genealogia"] = str(e)

    base["crias"] = crias_list

    # Consanguinidad en 3G
    consang_info: dict[str, Any] = {
        "evaluable": False,
        "consanguineo": False,
        "detalle": "No evaluable (registro incompleto de padre o madre)",
        "icono": "circleEmpty",
        "clase": "gris",
    }
    try:
        if an.get("madre_id") and an.get("padre_id"):
            es_c = db.verificar_consanguinidad(an["madre_id"], an["padre_id"])
            consang_info = {
                "evaluable": True,
                "consanguineo": es_c,
                "detalle": "⚠️ Cruzamiento consanguíneo detectado (padres emparentados en 3G)" if es_c else "✅ 0.0% (Líneas independientes en 3 generaciones)",
                "icono": "alert" if es_c else "shieldCheck",
                "clase": "rojo" if es_c else "verde",
            }
    except Exception:
        logger.error("seccion consanguinidad fallo", exc_info=True)

    # Texto ASCII del árbol para copiar y pegar a mano en Telegram/WhatsApp.
    # formatear_genealogia_animal_tab() devuelve HTML (<b>/<i>) porque el bot lo
    # envía con parse_mode="HTML" vía la API; aquí se convierte a *negrita*/_cursiva_
    # estilo WhatsApp, porque un chat manual no interpreta esas etiquetas HTML.
    try:
        from ..server.formatters import formatear_genealogia_animal_tab, html_telegram_a_texto_compartible
        texto_arbol = html_telegram_a_texto_compartible(formatear_genealogia_animal_tab(db, an["tag"]))
    except Exception:
        try:
            from src.server.formatters import formatear_genealogia_animal_tab, html_telegram_a_texto_compartible
            texto_arbol = html_telegram_a_texto_compartible(formatear_genealogia_animal_tab(db, an["tag"]))
        except Exception:
            texto_arbol = ""

    base["abuelo_pat"] = p_abuelo_pat
    base["abuela_pat"] = p_abuela_pat
    base["abuelo_mat"] = m_abuelo_mat
    base["abuela_mat"] = m_abuela_mat
    base["consanguinidad"] = consang_info
    base["texto_arbol"] = texto_arbol

    base["genealogia_3g"] = {
        "animal": {"id_animal": an.get("id_animal"), "tag": an.get("tag"), "nombre": an.get("nombre"), "raza": an.get("raza"), "sexo": an.get("sexo")},
        "padre": padre_info,
        "madre": madre_info,
        "abuelo_pat": p_abuelo_pat,
        "abuela_pat": p_abuela_pat,
        "abuelo_mat": m_abuelo_mat,
        "abuela_mat": m_abuela_mat,
        "bisabuelos": {
            "pat_pat_p": p_bisabuelo_pp,
            "pat_pat_m": p_bisabuela_pp,
            "pat_mat_p": p_bisabuelo_pm,
            "pat_mat_m": p_bisabuela_pm,
            "mat_pat_p": m_bisabuelo_mp,
            "mat_pat_m": m_bisabuela_mp,
            "mat_mat_p": m_bisabuelo_mm,
            "mat_mat_m": m_bisabuela_mm,
        },
        "consanguinidad": consang_info,
        "crias": crias_list,
        "texto_arbol": texto_arbol,
    }

    # 3. Edad zootécnica y días
    f_nac = to_date_safe(an.get("fecha_nacimiento"))
    edad_str = "S/D"
    edad_dias = None
    if f_nac:
        edad_dias = max(0, (hoy_date - f_nac).days)
        try:
            from .query.helpers import formatear_edad_zootecnica
            edad_str = formatear_edad_zootecnica(f_nac, hoy_date)
        except Exception:
            edad_str = f"{edad_dias} días"
    base["edad_str"] = edad_str
    base["edad_dias"] = edad_dias

    # Cría huérfana: activa, sin destetar, menor de 1 año y con la madre muerta.
    base["huerfana"] = None
    try:
        if (madre_info and str(madre_info.get("estado") or "").upper() == "MUERTO"
                and str(an.get("estado") or "").upper() == "ACTIVO"
                and edad_dias is not None and edad_dias <= 365
                and not db.query_one("SELECT 1 FROM destetes WHERE animal_id = ? LIMIT 1", (aid,))):
            m = db.query_one("SELECT MAX(fecha) f FROM muertes WHERE animal_id = ?", (madre_info["id_animal"],))
            base["huerfana"] = {"madre": madre_info["tag"], "fecha_muerte": (m["f"] if m else None)}
    except Exception:
        logger.error("seccion huerfana fallo", exc_info=True)

    try:
        base["acciones_manga"] = _acciones_manga_secado_destete(db, aid, an, madre_info, edad_dias,
                                                               base.get("ultimo_parto"))
    except Exception:
        logger.error("seccion acciones_manga fallo", exc_info=True)
        base["acciones_manga"] = {"secar": False, "destete": None}

    # 4. Categoría Zootécnica SG
    categoria_sg = "Sin clasificar"
    s_raw = str(an.get("sexo") or "").strip().lower()
    es_macho = bool(s_raw.startswith("m") or s_raw in ("macho", "toro", "ternero", "novillo", "buey"))
    if es_hembra:
        if edad_dias is not None:
            if edad_dias < 365:
                categoria_sg = "Hembras <1 año (Ternera)"
            elif edad_dias < 730:
                categoria_sg = "Hembras 1-2 años (Novilla levante)"
            elif edad_dias < 1460:
                categoria_sg = "Hembras 2-4 años (Novilla vientre)"
            elif edad_dias <= 2921:
                categoria_sg = "Hembras 4-8 años (Vaca adulta)"
            elif edad_dias <= 3651:
                categoria_sg = "Hembras 8-10 años"
            else:
                categoria_sg = "Hembras >10 años"
        else:
            categoria_sg = "Hembra adulta"
    elif es_macho:
        txt_info = f"{an.get('nombre') or ''} {an.get('notas') or ''} {an.get('tag') or ''}".upper()
        if re.search(r"\b(?:TORO|REPRODUCTOR|PADRON|SEMEN|PAJILLA)\b", txt_info) or (edad_dias is not None and edad_dias >= 913):
            categoria_sg = "Reproductor (Toro)"
        elif edad_dias is not None:
            if edad_dias < 365:
                categoria_sg = "Machos <1 año (Ternero)"
            elif edad_dias < 730:
                categoria_sg = "Machos 1-2 años (Novillo)"
            else:
                categoria_sg = "Machos >2 años"
        else:
            categoria_sg = "Macho"
    base["categoria"] = categoria_sg
    base["categoria_sg"] = categoria_sg

    # 5. Desempeño ponderal
    ultimo_peso = None
    if base.get("pesajes") and len(base["pesajes"]) > 0:
        p0 = base["pesajes"][0]
        ultimo_peso = {
            "peso_kg": p0.get("peso_kg"),
            "fecha": p0.get("fecha"),
            "gmd": p0.get("gmd_calculada"),
        }
    base["ultimo_peso"] = ultimo_peso

    peso_nac = None
    try:
        p_cria = db.query_one(
            "SELECT peso_nacimiento FROM partos WHERE id_cria = ? AND peso_nacimiento IS NOT NULL LIMIT 1",
            (aid,)
        )
        if p_cria and p_cria["peso_nacimiento"] is not None:
            peso_nac = float(p_cria["peso_nacimiento"])
    except Exception:
        pass
    base["peso_nacimiento"] = peso_nac

    # 6. Retiros sanitarios activos
    retiros_activos = []
    try:
        ret_rows = db.query(
            """SELECT producto, dosis, fecha_fin_retiro_leche, fecha_fin_retiro_carne
               FROM tratamientos
               WHERE animal_id = ?
                 AND ((fecha_fin_retiro_leche IS NOT NULL AND fecha_fin_retiro_leche >= ?)
                   OR (fecha_fin_retiro_carne IS NOT NULL AND fecha_fin_retiro_carne >= ?))
               ORDER BY fecha DESC""", (aid, hoy_iso, hoy_iso)
        )
        retiros_activos = _filas_dict(ret_rows)
    except Exception:
        logger.error("seccion retiros_activos fallo", exc_info=True)
    base["retiros_activos"] = retiros_activos
    base["en_retiro"] = len(retiros_activos) > 0

    # 7. Resumen zootécnico (fisiológico y reproductivo con rigor)
    estados_z = calcular_estados_zootecnicos(base)
    base["estado_fisiologico"] = estados_z["fisiologico"]
    base["estado_reproductivo"] = estados_z["reproductivo"]
    if base["estado_fisiologico"].get("codigo") == "TORO":
        # Un solo estado para toros: en servicio / descanso (ver tareas.estado_toros).
        try:
            try:
                from .tareas import estado_toros
            except ImportError:  # ejecución directa
                from src.engine.tareas import estado_toros  # type: ignore
            ts = next((t for t in estado_toros(db) if str(t["tag"]).upper() == str(base.get("tag") or "").upper()), None)
        except Exception:
            logger.error("ficha: estado del toro fallo", exc_info=True)
            ts = None
        if ts:
            ts["n_crias"] = len(base.get("crias") or [])
            base["toro_servicio"] = ts
            en_serv = ts["estado"] == "EN_SERVICIO"
            base["estado_reproductivo"] = {
                **base["estado_reproductivo"],
                "titulo": "En servicio" if en_serv else "En descanso",
                "badge": "En servicio" if en_serv else "En descanso",
                "color": "verde" if en_serv else "gris",
                "detalle": ts["motivo"],
            }
    base["estado_repro"] = estados_z["reproductivo"]["titulo"]
    base["dias_abiertos"] = estados_z["reproductivo"]["dias_abiertos"]
    base["alerta_repro"] = estados_z["reproductivo"]["alerta"]

    # 8. Traslados de potrero recientes
    try:
        t_rows = db.query(
            """SELECT t.fecha, t.motivo, po.nombre AS origen, pd.nombre AS destino
               FROM traslados t
               LEFT JOIN potreros po ON po.id = t.potrero_origen
               LEFT JOIN potreros pd ON pd.id = t.potrero_destino
               WHERE t.animal_id = ?
               ORDER BY t.fecha DESC, t.id DESC LIMIT 4""", (aid,)
        )
        base["traslados"] = _filas_dict(t_rows)
    except Exception:
        logger.error("seccion traslados fallo", exc_info=True)
        base["traslados"] = []

    # 9. Movimientos (ventas, compras, traslados, bajas)
    try:
        m_rows = db.query(
            """SELECT fecha, tipo_movimiento, procedencia_destino, precio, notas
               FROM movimientos
               WHERE animal_id = ?
               ORDER BY fecha DESC, id DESC LIMIT 20""", (aid,)
        )
        base["movimientos"] = _filas_dict(m_rows)
    except Exception:
        logger.error("seccion movimientos fallo", exc_info=True)
        base["movimientos"] = []

    # 10. Datos específicos de venta (solo aplicable si el animal está en estado VENDIDO)
    venta_info: Optional[dict[str, Any]] = None
    try:
        if str(an.get("estado") or "").upper() == "VENDIDO":
            v_row = db.query_one(
                """SELECT fecha, tipo_movimiento, procedencia_destino, precio, notas
                   FROM movimientos
                   WHERE animal_id = ? AND UPPER(tipo_movimiento) = 'VENTA'
                   ORDER BY fecha DESC, id DESC LIMIT 1""", (aid,)
            )
            if v_row:
                venta_info = dict(v_row)
                f_v = venta_info.get("fecha")
                # Verificar si se vendió junto a su madre en la misma fecha
                if an.get("madre_id") and f_v:
                    m_v = db.query_one(
                        """SELECT a.tag, a.nombre FROM movimientos mo
                           JOIN animales a ON a.id_animal = mo.animal_id
                           WHERE mo.animal_id = ? AND mo.fecha = ? AND UPPER(mo.tipo_movimiento) = 'VENTA' LIMIT 1""",
                        (an["madre_id"], f_v)
                    )
                    if m_v:
                        venta_info["madre_tag"] = m_v["tag"]
                        venta_info["madre_nombre"] = m_v["nombre"]
                # Verificar si se vendió con crías en la misma fecha
                if f_v:
                    c_v = db.query(
                        """SELECT a.tag, a.nombre FROM movimientos mo
                           JOIN animales a ON a.id_animal = mo.animal_id
                           WHERE a.madre_id = ? AND mo.fecha = ? AND UPPER(mo.tipo_movimiento) = 'VENTA'""",
                        (aid, f_v)
                    )
                    if c_v:
                        venta_info["crias_vendidas"] = [{"tag": r["tag"], "nombre": r["nombre"]} for r in c_v]
            else:
                venta_info = {
                    "fecha": None,
                    "tipo_movimiento": "VENTA",
                    "procedencia_destino": None,
                    "precio": None,
                    "notas": "Estado marcado como VENDIDO en base de datos",
                }
    except Exception as e:
        logger.error("seccion venta fallo", exc_info=True)
        errores["venta"] = str(e)
    base["venta"] = venta_info

    # 11. Datos específicos de muerte (si existe registro en muertes)
    muerte_info: Optional[dict[str, Any]] = None
    try:
        mu_row = db.query_one(
            """SELECT fecha, causa_presunta, notas
               FROM muertes
               WHERE animal_id = ?
               ORDER BY fecha DESC, id DESC LIMIT 1""", (aid,)
        )
        if mu_row:
            muerte_info = dict(mu_row)
        elif str(an.get("estado") or "").upper() == "MUERTO":
            muerte_info = {
                "fecha": None,
                "causa_presunta": "Sin causa registrada",
                "notas": "Estado marcado como MUERTO en base de datos",
            }
    except Exception as e:
        logger.error("seccion muerte fallo", exc_info=True)
        errores["muerte"] = str(e)
    base["muerte"] = muerte_info
    _baja = str(an.get("estado") or "").upper()
    if _baja in ("MUERTO", "VENDIDO", "DESCARTADO"):
        # Un animal dado de baja ya no se ordeña ni tiene ciclo reproductivo:
        # no mostrar "En ordeño" ni "Vacía (N d abiertos)" como si siguiera en el hato.
        _txt = {"MUERTO": "Murió", "VENDIDO": "Vendido", "DESCARTADO": "Descartado"}[_baja]
        _f = (base.get("muerte") or {}).get("fecha") if _baja == "MUERTO" else (base.get("venta") or {}).get("fecha")
        _det = f"{_txt}{' el ' + str(_f)[:10] if _f else ''}: ya no está en el hato."
        base["estado_fisiologico"] = {"codigo": "BAJA", "titulo": f"Dado de baja ({_txt.lower()})",
                                      "badge": "", "color": "gris", "icono": "cow", "detalle": _det}
        base["estado_reproductivo"] = {"codigo": "BAJA", "titulo": "Sin ciclo reproductivo",
                                       "badge": "", "color": "gris", "detalle": _det}
        if isinstance(base.get("lactancia"), dict):
            base["lactancia"] = {**base["lactancia"], "estado": _txt, "del_dias": None}
    if base.get("huerfana") and isinstance(base.get("estado_fisiologico"), dict):
        _h = base["huerfana"]
        base["estado_fisiologico"] = {
            **base["estado_fisiologico"],
            "detalle": f"Huérfana: su madre {_h['madre']} murió"
                       + (f" el {str(_h['fecha_muerte'])[:10]}" if _h.get("fecha_muerte") else "")
                       + ". Necesita tetero o vaca nodriza.",
        }

    # 12. Historial consolidado de bajas y movimientos
    historial_bajas: list[dict[str, Any]] = []
    if base.get("movimientos"):
        for m in base["movimientos"]:
            historial_bajas.append({
                "fecha": m.get("fecha"),
                "tipo": m.get("tipo_movimiento") or "MOVIMIENTO",
                "destino_causa": m.get("procedencia_destino") or "",
                "precio": m.get("precio"),
                "notas": m.get("notas") or "",
            })
    if muerte_info and muerte_info.get("fecha"):
        ya_existe = any(h.get("tipo", "").upper() in ("MUERTE", "BAJA") and h.get("fecha") == muerte_info["fecha"] for h in historial_bajas)
        if not ya_existe:
            historial_bajas.append({
                "fecha": muerte_info.get("fecha"),
                "tipo": "MUERTE",
                "destino_causa": muerte_info.get("causa_presunta") or "Muerte registrada",
                "precio": None,
                "notas": muerte_info.get("notas") or "",
            })
    historial_bajas.sort(key=lambda x: str(x.get("fecha") or ""), reverse=True)
    base["historial_bajas"] = historial_bajas

    # 13. Costeo zootécnico y valoración comercial en pie
    try:
        ref_mercado = db.precio_referencia_hoy("BOGOTA", "MACHO_GORDO")
        precio_kg = float(ref_mercado["precio"]) if ref_mercado and ref_mercado.get("precio") else 9200.0
        fuente_mercado = ref_mercado.get("plaza_label") if ref_mercado else "Bogotá · Frig. Guadalupe"
        fecha_mercado = ref_mercado.get("fecha") if ref_mercado else hoy_iso

        peso_kg = None
        if base.get("ultimo_peso") and base["ultimo_peso"].get("peso_kg"):
            peso_kg = float(base["ultimo_peso"]["peso_kg"])

        valor_comercial = round(peso_kg * precio_kg, 0) if peso_kg else None

        # Costos acumulados directos: con los gastos reales de la finca
        # (engine/costeo_real.py); los de referencia solo si no hay gastos.
        tarifas = tarifas_reales(db, hoy_date)
        c_insem = 0.0
        insem_ref = False
        for s in (base.get("servicios") or []):
            toro_cod = (s.get("toro_pajilla") or "").strip()
            if toro_cod:
                row_p = db.query_one("SELECT costo FROM pajuelas_inventario WHERE UPPER(codigo_toro) = UPPER(?) AND costo > 0 LIMIT 1", (toro_cod,))
                if row_p and row_p["costo"]:
                    c_insem += float(row_p["costo"])
                else:
                    c_insem += REF_PAJUELA
                    insem_ref = True
            else:
                c_insem += REF_SERVICIO_MONTA
                insem_ref = True

        cnt_t = db.query_one("SELECT COUNT(*) AS n FROM tratamientos WHERE animal_id = ?", (aid,))
        n_trats = cnt_t["n"] if cnt_t else len(base.get("tratamientos") or [])
        c_trat = float(n_trats * tarifas["tratamiento"])

        propios = gastos_del_animal(db, aid)
        meses_vida = max(1, round(edad_dias / 30.44)) if edad_dias else 12
        if propios["fecha_compra"]:
            try:
                dias_finca = (hoy_date - date.fromisoformat(propios["fecha_compra"])).days
                meses_vida = min(meses_vida, max(1, round(dias_finca / 30.44)))
            except ValueError:
                pass
        c_sostenimiento = float(min(meses_vida, 36) * tarifas["sostenimiento_mes"])

        c_propios = propios["gastos_propios"]
        c_compra = propios["compra"]

        costo_total = round(c_insem + c_trat + c_sostenimiento + c_propios + c_compra, 0)
        margen_bruto = round(valor_comercial - costo_total, 0) if valor_comercial is not None else None
        margen_pct = round((margen_bruto / valor_comercial) * 100, 1) if (valor_comercial and margen_bruto is not None) else None

        base["costeo_zootecnico"] = {
            "disponible": True,
            "peso_kg": peso_kg,
            "precio_kg_mercado": precio_kg,
            "fuente_mercado": fuente_mercado,
            "fecha_mercado": fecha_mercado,
            "valor_comercial_estimado": valor_comercial,
            "costo_inseminacion": c_insem,
            "costo_tratamientos": c_trat,
            "costo_sostenimiento": c_sostenimiento,
            "costo_gastos_propios": c_propios,
            "costo_compra": c_compra,
            "sostenimiento_mes": tarifas["sostenimiento_mes"],
            "sostenimiento_real": tarifas["sostenimiento_real"],
            "tratamiento_unitario": tarifas["tratamiento"],
            "tratamiento_real": tarifas["tratamiento_real"],
            "inseminacion_real": not insem_ref,
            "meses_datos": tarifas["meses_datos"],
            "costo_total_acumulado": costo_total,
            "margen_bruto_estimado": margen_bruto,
            "margen_bruto_pct": margen_pct,
        }
    except Exception as e:
        logger.error("seccion costeo_zootecnico fallo", exc_info=True)
        errores["costeo_zootecnico"] = str(e)
        base["costeo_zootecnico"] = None

    if errores:
        base["errores"] = errores
    return base



# --------------------------------------------------------------------------- #
# WS-X5 / WS-X2 — Búsqueda (autocompletar) y resolución flexible de arete/RFID
# --------------------------------------------------------------------------- #

def datos_buscar(db: Database, q: str, limite: int = 8) -> dict:
    """Autocompletar: animales ACTIVOS y potreros cuyo tag/nombre contenga ``q``.

    Usado por el buscador de la PWA (datalist). Siempre restringe el
    inventario a ``estado='ACTIVO'`` (regla fundamental AGENTS.md).
    """
    texto = str(q or "").strip()
    out: dict[str, Any] = {"animales": [], "potreros": []}
    errores: dict[str, str] = {}
    if not texto:
        # Selector de potreros y animales activos: con búsqueda vacía se devuelve
        # la lista completa de potreros vigentes y de animales activos para
        # alimentar los datalists de la PWA (#dl-potreros y #dl-tags).
        try:
            filas_p = db.query(
                f"SELECT nombre, codigo FROM potreros WHERE {SQL_POTRERO_REAL} "
                "ORDER BY nombre LIMIT 200"
            )
            out["potreros"] = _filas_dict(filas_p)
        except Exception as e:
            logger.error("seccion potreros_lista_completa fallo", exc_info=True)
            errores["potreros"] = str(e)
        try:
            filas_a = db.query(
                # fecha_nacimiento y potrero: el resumen del arete en
                # Registrar los usa sin señal (ver js/37-resumen-arete.js).
                """SELECT a.tag, a.nombre, a.sexo, a.raza, a.fecha_nacimiento,
                          COALESCE(p.nombre, p.codigo) AS potrero
                   FROM animales a LEFT JOIN potreros p ON p.id = a.potrero_id
                   WHERE a.estado = 'ACTIVO' AND a.tag IS NOT NULL
                   ORDER BY a.tag LIMIT 500"""
            )
            out["animales"] = _filas_dict(filas_a)
        except Exception as e:
            logger.error("seccion animales_lista_completa fallo", exc_info=True)
            errores["animales"] = str(e)
        if errores:
            out["errores"] = errores
        return out
    try:
        like = f"%{texto}%"
        filas = db.query(
            """SELECT a.tag, a.nombre, a.sexo, a.raza FROM animales a
               WHERE a.estado = 'ACTIVO' AND a.tag IS NOT NULL
                 AND (UPPER(a.tag) LIKE UPPER(?) OR UPPER(COALESCE(a.nombre,'')) LIKE UPPER(?))
               ORDER BY a.tag LIMIT ?""",
            (like, like, max(limite, 50)),
        )
        out["animales"] = _filas_dict(filas)
    except Exception as e:
        logger.error("seccion buscar_animales fallo", exc_info=True)
        errores["animales"] = str(e)
    try:
        like = f"%{texto}%"
        filas_p = db.query(
            f"""SELECT nombre, codigo FROM potreros
               WHERE {SQL_POTRERO_REAL}
                 AND (UPPER(COALESCE(nombre,'')) LIKE UPPER(?)
                  OR UPPER(COALESCE(codigo,'')) LIKE UPPER(?))
               ORDER BY nombre LIMIT ?""",
            (like, like, limite),
        )
        out["potreros"] = _filas_dict(filas_p)
    except Exception as e:
        logger.error("seccion buscar_potreros fallo", exc_info=True)
        errores["potreros"] = str(e)
    if errores:
        out["errores"] = errores
    return out


def resolver_tag_flexible(db: Database, candidato: str, limite: int = 6) -> dict:
    """Resuelve un identificador (arete/RFID/lector de corral) a un animal.

    Estrategias en orden:
    1. match exacto / normalizado (sin guiones, espacios, puntos) vía db.animal_id.
    2. si el candidato es numérico, probar variantes con prefijos conocidos
       (a009, n069, v047, ja26) y relleno con ceros — patrón real de los
       aretes de la finca (misma lógica que ``buscar_foto_animal``).
    3. si el candidato parece código RFID largo (>=10 dígitos), probar los
       últimos 3-8 dígitos como tag numérico.
    4. si no hay match exacto, devolver sugerencias de animales parecidos.

    Devuelve dict con ``existe``/datos del animal o ``sugerencias``. Solo
    lectura, nunca crea ni modifica animales.
    """
    errores: dict[str, str] = {}
    t = str(candidato or "").strip()
    if not t:
        return {"existe": False, "sugerencias": []}
    try:
        aid = db.resolve_animal(t, crear=False)
        if aid is None:
            t_clean = t.upper().replace("-", "").replace(" ", "").replace(".", "")
            aid = db.animal_id(t_clean)
        # Candidato numérico: probar prefijos habituales (a/n/v/ja).
        if aid is None and t_clean.isdigit():
            digitos = t_clean.lstrip("0")
            for pref in ("A", "N", "V", "JA"):
                for pad in (3, 2):
                    variante = f"{pref}{digitos.zfill(pad)}"
                    aid = db.animal_id(variante)
                    if aid:
                        break
                if aid:
                    break
            if aid is None and len(t_clean) >= 6:
                # Posible código RFID largo: usar la cola numérica.
                for n in range(4, 2, -1):
                    aid = db.animal_id(t_clean[-n:].lstrip("0") or t_clean[-n:])
                    if aid:
                        break
        if aid is not None:
            an = db.get_animal(aid)
            # Regla fundamental de inventario: la identificación en corral es
            # para el hato PRESENTE. Un animal VENDIDO/MUERTO/HISTORICO no debe
            # devolverse como match exacto de una lectura de arete (caería a
            # sugerencias de animales ACTIVOS).
            if an and str(an["estado"] or "").upper() == "ACTIVO":
                return {"existe": True, "tag": an["tag"], "nombre": an["nombre"],
                        "sexo": an["sexo"], "raza": an["raza"],
                        "estado": an["estado"]}
        # Sugerencias difusas sobre animales ACTIVOS (tag con substring o dígitos comunes).
        sugs: list[dict] = []
        try:
            like = f"%{t_clean[-5:]}%"
            filas = db.query(
                """SELECT tag, nombre, sexo FROM animales
                   WHERE estado='ACTIVO' AND tag IS NOT NULL
                     AND (UPPER(tag) LIKE UPPER(?) OR REPLACE(REPLACE(REPLACE(UPPER(tag),'-',''),' ',''),'.','') LIKE UPPER(?))
                   ORDER BY tag LIMIT ?""",
                (like, like, limite),
            )
            sugs = _filas_dict(filas)
        except Exception as e:
            logger.error("seccion sugerencias fallo", exc_info=True)
            errores["sugerencias"] = str(e)
        out: dict[str, Any] = {"existe": False, "sugerencias": sugs}
        if errores:
            out["errores"] = errores
        return out
    except Exception as e:
        logger.error("seccion resolver_tag fallo", exc_info=True)
        errores["resolver"] = str(e)
        return {"existe": False, "sugerencias": [], "errores": errores}


# --------------------------------------------------------------------------- #
# WS-5 — Nuevas vistas del dashboard (Inventario SG, Población, Genética, Agenda)
# --------------------------------------------------------------------------- #

def _brackets_a_filas(datos_brackets: dict) -> list[dict]:
    """Convierte el dict de ``calcular_brackets_inventario_sg`` (helpers.py)
    en filas serializables para el frontend (WS-5). Fuente única de la regla
    de brackets: NO se redefine aquí, solo se adapta la forma."""
    filas = []
    for label, count, pct, acum in datos_brackets.get("filas", []):
        filas.append({
            "categoria": label,
            "n": count,
            "pct": round(pct, 2),
            "acum": round(acum, 2),
        })
    return filas


def _piramide_desde_brackets(brackets: dict) -> list[dict]:
    """Pirámide hembras/machos en 3 bandas comparables (<1, 1-2, 2+).

    Mismo origen que ``calcular_brackets_inventario_sg``: las hembras "2+"
    suman sus brackets 2-4/4-8/8-10/>10 y los machos "2+" suman >2 años más
    reproductores (SG separa reproductores solo en machos).
    """
    if not brackets:
        return []
    hb = brackets.get("h_brackets", {})
    mb = brackets.get("m_brackets", {})

    def _s(d, *k):
        return int(sum(int(d.get(x, 0)) for x in k))

    return [
        {"banda": "< 1 año", "hembras": _s(hb, "menor_1"), "machos": _s(mb, "menor_1")},
        {"banda": "1 - 2 años", "hembras": _s(hb, "1_2"), "machos": _s(mb, "1_2")},
        {"banda": "2+ años", "hembras": _s(hb, "2_4", "4_8", "8_10", "mayor_10"),
         "machos": _s(mb, "mayor_2", "reproductor")},
    ]


def _edad_promedio_anios(db: Database) -> Optional[float]:
    """Edad promedio (años) de animales ACTIVOS con fecha de nacimiento."""
    try:
        row = db.query_one(
            """SELECT AVG(julianday('now') - julianday(fecha_nacimiento)) AS dias
               FROM animales WHERE estado='ACTIVO' AND fecha_nacimiento IS NOT NULL"""
        )
        if row and row["dias"] is not None:
            return round(float(row["dias"]) / 365.25, 2)
    except Exception:
        logger.error("seccion edad_promedio fallo", exc_info=True)
    return None


def _gmd_recientes(db: Database, limite: int = 15) -> list[dict]:
    """Últimos pesajes con GMD de animales ACTIVOS (para la vista unificada)."""
    try:
        return _filas_dict(db.query(
            """SELECT a.tag, p.fecha, p.peso_kg, p.gmd_calculada FROM pesajes p
               JOIN animales a ON a.id_animal = p.animal_id
               WHERE a.estado = 'ACTIVO' AND p.gmd_calculada IS NOT NULL
               ORDER BY p.fecha DESC LIMIT ?""",
            (limite,),
        ))
    except Exception:
        logger.error("seccion gmd_reciente fallo", exc_info=True)
        return []


def _por_potrero(db: Database) -> list[dict]:
    """Cabezas ACTIVAS por potrero vigente, solo potreros reales (geom WGS84);
    añade "Sin potrero" solo si hay activos sin potrero vigente."""
    return _inventario_por_potrero_real(db)


def datos_inventario(db: Database) -> dict:
    """Resumen unificado Inventario + Población (vista única del hato).

    Reutiliza ``engine.query.helpers.calcular_brackets_inventario_sg`` (la
    misma función que usa el bot de Telegram para /animales y /status) para
    que la PWA y Telegram nunca muestren brackets distintos. Incluye la
    pirámide etaria, la edad promedio, los últimos pesajes con GMD y la
    distribución por potrero para mostrar todo el hato en una sola vista sin
    repetir información.
    """
    errores: dict[str, str] = {}
    try:
        from .query.helpers import calcular_brackets_inventario_sg
        brackets = calcular_brackets_inventario_sg(db)
    except Exception as e:
        logger.error("seccion inventario_brackets fallo", exc_info=True)
        errores["brackets"] = str(e)
        brackets = {}
    gmd = _gmd_recientes(db)
    out: dict[str, Any] = {
        "filas": _brackets_a_filas(brackets) if brackets else [],
        "total_activos": brackets.get("total_activos", 0) if brackets else 0,
        "total_hembras": brackets.get("total_hembras", 0) if brackets else 0,
        "total_machos": brackets.get("total_machos", 0) if brackets else 0,
        "total_sin_sexo": brackets.get("total_sin_sexo", 0) if brackets else 0,
        "terneros_menor_12m": brackets.get("terneros_menor_12m", 0) if brackets else 0,
        "piramide": _piramide_desde_brackets(brackets),
        "edad_promedio": _edad_promedio_anios(db),
        "gmd_reciente": gmd,
        "por_potrero": _por_potrero(db),
        "estructura_hato": _estructura_hato(db),
        "tasa_descarte": _tasa_descarte_anual(db),
    }
    try:
        out["animales_sin"] = datos_animales_sin(db)
    except Exception as e:
        logger.error("seccion animales_sin fallo", exc_info=True)
        errores["animales_sin"] = str(e)
    try:
        try:
            from .calidad_datos import revisar_datos
        except ImportError:  # ejecución directa
            from src.engine.calidad_datos import revisar_datos  # type: ignore
        out["datos_revisar"] = revisar_datos(db)
    except Exception as e:
        logger.error("seccion datos_revisar fallo", exc_info=True)
        errores["datos_revisar"] = str(e)
        out["datos_revisar"] = []
    if errores:
        out["errores"] = errores
    return out


# "Animales sin…" (calidad de datos del hato, estilo Software Ganadero).
# clave -> (etiqueta, ayuda). El orden es el de la tabla en Inventario.
ANIMALES_SIN: list[tuple[str, str, str]] = [
    ("potrero", "Potrero", "Sin potrero vigente (ni asignado ni por traslado)"),
    ("sexo", "Sexo", "Sexo sin registrar"),
    ("nacimiento", "Fecha de nacimiento", "Sin fecha de nacimiento"),
    ("raza", "Raza", "Sin raza ni composición racial"),
    ("composicion", "Composición racial (% sangre)", "Sin desglose de razas por porcentaje"),
    ("hierro", "Hierro", "Sin hierro registrado"),
    ("color", "Color", "Sin color registrado"),
    ("chip", "Chip / IDE electrónico", "Sin identificación electrónica"),
    ("foto", "Foto", "Sin ninguna foto"),
    ("madre", "Crías sin madre", "Menores de 12 meses sin madre asignada"),
    ("padre", "Crías sin padre", "Menores de 12 meses sin padre asignado"),
    ("vacas_sin_cria", "Vacas sin cría", "Parto en los últimos 300 días sin cría asociada"),
    ("peso_nacer", "Crías sin peso al nacer", "Menores de 12 meses sin peso al nacimiento"),
    ("pesaje", "Sin pesaje en 90 días", "Ningún pesaje en los últimos 90 días"),
    ("cc", "Vacas sin condición corporal (90 días)", "Hembras de 2+ años sin condición corporal en 90 días"),
]
ETIQUETAS_ANIMALES_SIN = {c: e for c, e, _ in ANIMALES_SIN}


def _edades_activos(db: Database, hoy: date) -> dict[int, Optional[int]]:
    """Edad en días de cada animal ACTIVO: fecha de nacimiento o, si falta,
    la fecha del parto donde figura como cría."""
    from ..utils import to_date
    filas = db.query(
        "SELECT a.id_animal, a.fecha_nacimiento, "
        "(SELECT MAX(p.fecha) FROM partos p WHERE p.id_cria = a.id_animal) AS f_parto "
        "FROM animales a WHERE a.estado = 'ACTIVO'"
    )
    edades: dict[int, Optional[int]] = {}
    for r in filas:
        f = to_date(r["fecha_nacimiento"]) or to_date(r["f_parto"])
        edades[r["id_animal"]] = (hoy - f).days if f else None
    return edades


def _ids_sin_potrero(db: Database) -> set[int]:
    """Misma regla que query.helpers.contar_animales_sin_potrero (potrero
    vigente real), devolviendo los ids."""
    from ..db.database import SQL_POTRERO_REAL, POTRERO_VIGENTE_SUBQUERY
    validos = {r["id"] for r in db.query(f"SELECT id FROM potreros WHERE {SQL_POTRERO_REAL}")}
    return {
        r["id_animal"] for r in db.query(
            f"SELECT a.id_animal, {POTRERO_VIGENTE_SUBQUERY} AS pid FROM animales a WHERE a.estado = 'ACTIVO'"
        ) if r["pid"] is None or r["pid"] not in validos
    }


def ids_animales_sin(db: Database, clave: str, hoy: Optional[date] = None) -> set[int]:
    """Ids de animales ACTIVOS a los que les falta el dato ``clave``
    (ver ANIMALES_SIN). Clave desconocida -> conjunto vacío."""
    hoy = hoy or date.today()
    vacio = "(a.{c} IS NULL OR TRIM(a.{c}) = '')"

    def _q(where: str, params: tuple = ()) -> set[int]:
        return {r["id_animal"] for r in db.query(
            f"SELECT a.id_animal FROM animales a WHERE a.estado = 'ACTIVO' AND {where}", params)}

    def _crias() -> set[int]:
        return {aid for aid, e in _edades_activos(db, hoy).items() if e is not None and e < 365}

    hace90 = (hoy - timedelta(days=90)).isoformat()
    if clave == "potrero":
        return _ids_sin_potrero(db)
    if clave == "sexo":
        return _q("(a.sexo IS NULL OR TRIM(a.sexo) = '' OR LOWER(TRIM(a.sexo)) IN "
                  "('i', 'indefinido', 'indeterminado', 'desconocido', '?'))")
    if clave == "nacimiento":
        return _q(vacio.format(c="fecha_nacimiento"))
    if clave == "raza":
        return _q(vacio.format(c="raza") + " AND NOT EXISTS (SELECT 1 FROM composicion_racial cr "
                  "WHERE cr.animal_id = a.id_animal)")
    if clave == "composicion":
        return _q("NOT EXISTS (SELECT 1 FROM composicion_racial cr WHERE cr.animal_id = a.id_animal)")
    if clave in ("hierro", "color", "chip"):
        return _q(vacio.format(c=clave))
    if clave == "foto":
        return _q("NOT EXISTS (SELECT 1 FROM fotos f WHERE f.animal_id = a.id_animal "
                  "OR (f.tag IS NOT NULL AND UPPER(f.tag) = UPPER(a.tag)))")
    if clave == "madre":
        return _crias() & _q("a.madre_id IS NULL")
    if clave == "padre":
        return _crias() & _q("a.padre_id IS NULL")
    if clave == "vacas_sin_cria":
        return {r["vaca_id"] for r in db.query(
            "SELECT DISTINCT p.vaca_id FROM partos p JOIN animales a ON a.id_animal = p.vaca_id "
            "WHERE a.estado = 'ACTIVO' AND p.fecha >= ? AND p.id_cria IS NULL "
            "AND UPPER(COALESCE(p.tipo_evento, 'PARTO')) IN ('PARTO', 'GEMELAR') "
            # Nacido muerto: no hay cría que registrar.
            "AND UPPER(COALESCE(p.estado_cria, '')) != 'MUERTO'",
            ((hoy - timedelta(days=300)).isoformat(),))}
    if clave == "peso_nacer":
        con_peso = {r["id_cria"] for r in db.query(
            "SELECT DISTINCT id_cria FROM partos WHERE id_cria IS NOT NULL AND peso_nacimiento > 0")}
        return _crias() - con_peso
    if clave == "pesaje":
        return _q("NOT EXISTS (SELECT 1 FROM pesajes pe WHERE pe.animal_id = a.id_animal AND pe.fecha >= ?)",
                  (hace90,))
    if clave == "cc":
        adultas = {aid for aid, e in _edades_activos(db, hoy).items() if e is not None and e >= 730}
        return adultas & _q("LOWER(SUBSTR(COALESCE(a.sexo, ''), 1, 1)) = 'h' AND NOT EXISTS "
                            "(SELECT 1 FROM condicion_corporal c WHERE c.animal_id = a.id_animal AND c.fecha >= ?)",
                            (hace90,))
    return set()


def datos_animales_sin(db: Database, hoy: Optional[date] = None) -> dict:
    """Tabla "Animales sin…": cuántos animales ACTIVOS no tienen cada dato."""
    r = db.query_one("SELECT COUNT(*) AS n FROM animales WHERE estado = 'ACTIVO'")
    total = int(r["n"]) if r else 0
    filas = []
    for clave, etiqueta, ayuda in ANIMALES_SIN:
        try:
            n = len(ids_animales_sin(db, clave, hoy=hoy))
        except Exception:
            logger.error("animales_sin %s fallo", clave, exc_info=True)
            continue
        filas.append({
            "clave": clave, "etiqueta": etiqueta, "ayuda": ayuda, "total": n,
            "pct": round(n / total * 100, 1) if total else 0.0,
        })
    return {"total_activos": total, "filas": filas}


def _estructura_hato(db: Database) -> dict:
    """Estructura del hato (9 categorías SG: CH/HL/NV/VP/VS/CM/ML/MC/REP) con
    % y UGG estimado, para la sección "Estructura del hato" de Inventario."""
    try:
        from .query.helpers import calcular_estructura_hato_sg
        return calcular_estructura_hato_sg(db)
    except Exception:
        logger.error("seccion estructura_hato fallo", exc_info=True)
        return {"filas": [], "total": 0, "total_ugg": 0.0}


def _tasa_descarte_anual(db: Database, hoy: Optional[date] = None) -> Optional[dict]:
    """% de salidas (venta + muerte) del año calendario actual, sobre una base
    que aproxima el hato de inicio de año (activos actuales + salidas del
    año) para no necesitar un snapshot histórico que no existe."""
    hoy = hoy or date.today()
    try:
        ano = hoy.year
        desde = f"{ano}-01-01"
        ventas = db.query_one(
            "SELECT COUNT(*) n FROM movimientos WHERE tipo_movimiento = 'VENTA' AND fecha >= ?",
            (desde,),
        )["n"]
        muertes = db.query_one(
            "SELECT COUNT(*) n FROM muertes WHERE fecha >= ?", (desde,)
        )["n"]
        activos = db.query_one("SELECT COUNT(*) n FROM animales WHERE estado = 'ACTIVO'")["n"]
        salidas = ventas + muertes
        base = activos + salidas
        return {
            "ano": ano,
            "ventas": ventas,
            "muertes": muertes,
            "salidas": salidas,
            "pct": round(salidas / base * 100, 2) if base else 0.0,
        }
    except Exception:
        logger.error("seccion tasa_descarte fallo", exc_info=True)
        return None


def datos_poblacion(db: Database) -> dict:
    """Composición etaria del hato (endpoint compatible; vista unificada usa
    ``datos_inventario`` que ahora incluye pirámide/edad/GMD)."""
    errores: dict[str, str] = {}
    try:
        from .query.helpers import calcular_brackets_inventario_sg
        brackets = calcular_brackets_inventario_sg(db)
    except Exception as e:
        logger.error("seccion poblacion_brackets fallo", exc_info=True)
        errores["brackets"] = str(e)
        brackets = {}
    gmd = _gmd_recientes(db)
    out: dict[str, Any] = {
        "filas": _brackets_a_filas(brackets) if brackets else [],
        "total_activos": brackets.get("total_activos", 0) if brackets else 0,
        "total_hembras": brackets.get("total_hembras", 0) if brackets else 0,
        "total_machos": brackets.get("total_machos", 0) if brackets else 0,
        "edad_promedio": _edad_promedio_anios(db),
        "gmd_reciente": gmd,
        "piramide": _piramide_desde_brackets(brackets),
    }
    if errores:
        out["errores"] = errores
    return out


def _resumen_genetico(db: Database) -> dict:
    """Resumen genético del hato ACTIVO (compartido por la vista y su donut)."""
    from collections import defaultdict
    animales_activos = _filas_dict(db.query(
        "SELECT id_animal, tag, COALESCE(NULLIF(TRIM(raza), ''), 'SIN RAZA') as raza, nombre, sexo "
        "FROM animales WHERE estado = 'ACTIVO' ORDER BY tag"
    ))
    rows_comp = db.query(
        "SELECT animal_id, raza, porcentaje FROM composicion_racial ORDER BY animal_id, porcentaje DESC"
    )
    comp_por_animal: dict[int, list[dict]] = defaultdict(list)
    for r in rows_comp:
        comp_por_animal[int(r["animal_id"])].append({
            "raza": r["raza"],
            "porcentaje": float(r["porcentaje"] or 0.0),
        })
    return calcular_resumen_genetico_hato(animales_activos, comp_por_animal)


def datos_genetica(db: Database, hoy: Optional[date] = None) -> dict:
    """Distribución racial y zootécnica del hato ACTIVO: resumen por grados de sangre,
    pool genético global y agrupación por familias de cruces (F1, 1/2, 3/4, 5/8, etc.).
    """
    errores: dict[str, str] = {}
    resumen_gen: dict[str, Any] = {
        "total": 0,
        "total_activos": 0,
        "tipificados": 0,
        "pct_tipificados": 0.0,
        "indeterminados": 0,
        "grados_resumen": [],
        "pool_racial": [],
        "patrones_cruces": [],
        "filas": [],
    }
    try:
        resumen_gen = _resumen_genetico(db)
    except Exception as e:
        logger.error("seccion genetica fallo", exc_info=True)
        errores["genetica"] = str(e)

    pajuelas_inactivas = []
    try:
        pajuelas = _filas_dict(db.query(
            """SELECT codigo_toro, raza, procedencia, canastilla, cantidad FROM pajuelas_inventario
               WHERE COALESCE(estado, 'ACTIVO') = 'ACTIVO'
               ORDER BY cantidad DESC LIMIT 20"""
        ))
        pajuelas_inactivas = _filas_dict(db.query(
            """SELECT codigo_toro, raza, procedencia, canastilla, cantidad FROM pajuelas_inventario
               WHERE COALESCE(estado, 'ACTIVO') != 'ACTIVO'
               ORDER BY codigo_toro ASC"""
        ))
        for pj in pajuelas:
            pj["raza"] = nombre_raza_sg(pj.get("raza"))
        for pj in pajuelas_inactivas:
            pj["raza"] = nombre_raza_sg(pj.get("raza"))
        tot_pj = db.query_one(
            "SELECT COUNT(*) toros, COALESCE(SUM(cantidad), 0) unidades FROM pajuelas_inventario "
            "WHERE COALESCE(estado, 'ACTIVO') = 'ACTIVO' AND cantidad > 0"
        )
        pajuelas_totales = {"toros": int(tot_pj["toros"] or 0), "unidades": int(tot_pj["unidades"] or 0)}
    except Exception as e:
        logger.error("seccion pajuelas_inventario fallo", exc_info=True)
        errores["pajuelas_inventario"] = str(e)
        pajuelas = []
        pajuelas_inactivas = []
        pajuelas_totales = {"toros": 0, "unidades": 0}

    try:
        termos = _filas_dict(db.query(
            """SELECT fecha_recarga, proxima_recarga, dias_intervalo FROM termo_nitrogeno
               ORDER BY fecha_recarga DESC LIMIT 10"""
        ))
    except Exception as e:
        logger.error("seccion termo_nitrogeno fallo", exc_info=True)
        errores["termo_nitrogeno"] = str(e)
        termos = []

    termo_estado = None
    if termos:
        prox = to_date_safe(termos[0].get("proxima_recarga"))
        if prox:
            dias = ((hoy or date.today()) - prox).days
            termo_estado = {"proxima_recarga": prox.isoformat(), "dias_vencido": max(0, dias),
                            "vencido": dias > 0}

    out: dict[str, Any] = {
        **resumen_gen,
        "pajuelas_inventario": pajuelas,
        "pajillas_inventario": pajuelas,
        "pajuelas_inactivas": pajuelas_inactivas,
        "pajillas_inactivas": pajuelas_inactivas,
        "pajuelas_totales": pajuelas_totales,
        "pajillas_totales": pajuelas_totales,
        "termo_nitrogeno": termos,
        "termo_estado": termo_estado,
    }
    if errores:
        out["errores"] = errores
    return out


_ETIQUETA_TIPO_ALERTA = {
    "PARTO_ESPERADO": "🐄 Parto esperado",
    "ECOGRAFIA": "🩺 Ecografía (d35)",
    "PALPACION": "✋ Palpación (d60)",
    "SECADO": "🥛 Secado",
    "RECARGA_NITROGENO": "❄️ Recarga N₂",
    "CELO_PROGRAMADO": "🌡️ Inseminación programada",
    "INSUMINACION_PROGRAMADA": "🌡️ Inseminación programada",
    "RETIRO_LECHE": "⛔ Fin retiro leche",
    "RETIRO_CARNE": "⛔ Fin retiro carne",
    "DESTETE": "🍼 Destete",
}


def datos_agenda(db: Database, dias: int = 7) -> dict:
    """Agenda próxima (ventana de ``dias``): alertas PENDIENTES con fecha
    programada (partos, eco d35, palpación d60, secados, recargas de N₂) más
    los retiros sanitarios ACTIVOS — lo que el mayordomo debe saber HOY.
    Incluye además los recordatorios de campo PENDIENTES
    (``recordatorios_programados``, misma tabla del comando ``/programar``:
    vencidos + próximos dentro de la ventana) para que la vista Agenda y la
    campanita muestren una sola lista coherente sin duplicar lógica.
    """
    errores: dict[str, str] = {}
    hoy = date.today()
    hoy_iso = hoy.isoformat()
    limite = (hoy + timedelta(days=dias)).isoformat()
    eventos: list[dict] = []
    try:
        rows = db.query(
            """SELECT a.tipo_alerta, a.fecha_programada, a.descripcion, a.animal_id,
                      an.tag AS animal_tag
               FROM alertas a LEFT JOIN animales an ON an.id_animal = a.animal_id
               WHERE a.estado = 'PENDIENTE'
                 AND (a.animal_id IS NULL OR an.estado = 'ACTIVO')
                 AND a.fecha_programada IS NOT NULL
                 AND a.fecha_programada >= ? AND a.fecha_programada <= ?
               ORDER BY a.fecha_programada, a.id LIMIT 80""",
            (hoy_iso, limite),
        )
        for r in _filas_dict(rows):
            fprog = str(r.get("fecha_programada") or "")[:10]
            try:
                faltan = (date.fromisoformat(fprog) - hoy).days if fprog else None
            except Exception:
                faltan = None
            eventos.append({
                "tipo": r.get("tipo_alerta"),
                "etiqueta": _ETIQUETA_TIPO_ALERTA.get(r.get("tipo_alerta"), r.get("tipo_alerta")),
                "fecha": fprog,
                "faltan_dias": faltan,
                "descripcion": r.get("descripcion"),
                "tag": r.get("animal_tag"),
            })
    except Exception as e:
        logger.error("seccion agenda_alertas fallo", exc_info=True)
        errores["alertas"] = str(e)
    retiros: list[dict] = []
    try:
        rows_ret = db.query(
            """SELECT a.tag, t.producto, t.fecha_fin_retiro_leche, t.fecha_fin_retiro_carne
               FROM tratamientos t JOIN animales a ON a.id_animal = t.animal_id
               WHERE a.estado = 'ACTIVO'
               AND ((t.fecha_fin_retiro_leche IS NOT NULL AND t.fecha_fin_retiro_leche >= ?)
                OR (t.fecha_fin_retiro_carne IS NOT NULL AND t.fecha_fin_retiro_carne >= ?))
               ORDER BY t.fecha DESC LIMIT 20""",
            (hoy_iso, hoy_iso),
        )
        for r in _filas_dict(rows_ret):
            leche = r.get("fecha_fin_retiro_leche")
            carne = r.get("fecha_fin_retiro_carne")
            def _faltan(f: Optional[str]) -> Optional[int]:
                if not f:
                    return None
                try:
                    return (date.fromisoformat(str(f)[:10]) - hoy).days
                except Exception:
                    return None
            retiros.append({
                "tag": r.get("tag"),
                "producto": r.get("producto"),
                "fin_leche": str(leche)[:10] if leche else None,
                "fin_carne": str(carne)[:10] if carne else None,
                "fin_leche_dias": _faltan(leche),
                "fin_carne_dias": _faltan(carne),
            })
    except Exception as e:
        logger.error("seccion agenda_retiros fallo", exc_info=True)
        errores["retiros"] = str(e)

    # Recordatorios de campo (/programar): tareas pendientes de todo el equipo
    # Reusa la misma tabla y estados PENDIENTE/ENVIADO/REALIZADO del Despacho Matutino.
    recordatorios: list[dict] = []
    recordatorios_completados: list[dict] = []
    try:
        rows_rec = db.query(
            """SELECT id, mensaje, fecha_programada, hora, estado, creado_por,
                      COALESCE(creado_por_nombre, '') AS creado_por_nombre,
                      asignado_a, asignado_a_id, tipo_objetivo, animal_tag, potrero_nombre,
                      tipo_tarea, prioridad, completado_en, completado_por,
                      notas_completado, foto_completado
               FROM recordatorios_programados
               WHERE estado = 'PENDIENTE'
               ORDER BY
                 CASE WHEN UPPER(COALESCE(prioridad, 'NORMAL')) = 'URGENTE' THEN 0 ELSE 1 END,
                 CASE WHEN fecha_programada IS NULL THEN 1 ELSE 0 END,
                 fecha_programada, hora, id LIMIT 80"""
        )
        for r in _filas_dict(rows_rec):
            fprog = str(r.get("fecha_programada") or "")[:10] or None
            try:
                faltan = (date.fromisoformat(fprog) - hoy).days if fprog else None
            except Exception:
                faltan = None
            recordatorios.append({
                "id": r.get("id"),
                "mensaje": r.get("mensaje"),
                "fecha": fprog,
                "hora": r.get("hora"),
                "faltan_dias": faltan,
                "estado": r.get("estado") or "PENDIENTE",
                "creado_por": r.get("creado_por"),
                "creado_por_nombre": r.get("creado_por_nombre"),
                "asignado_a": r.get("asignado_a"),
                "asignado_a_id": r.get("asignado_a_id"),
                "tipo_objetivo": r.get("tipo_objetivo"),
                "animal_tag": r.get("animal_tag"),
                "potrero_nombre": r.get("potrero_nombre"),
                "tipo_tarea": r.get("tipo_tarea"),
                "prioridad": r.get("prioridad") or "NORMAL",
            })
    except Exception as e:
        logger.error("seccion agenda_recordatorios fallo", exc_info=True)
        errores["recordatorios"] = str(e)

    try:
        rows_comp = db.query(
            """SELECT id, mensaje, fecha_programada, hora, estado, creado_por,
                      COALESCE(creado_por_nombre, '') AS creado_por_nombre,
                      asignado_a, asignado_a_id, tipo_objetivo, animal_tag, potrero_nombre,
                      tipo_tarea, prioridad, completado_en, completado_por,
                      notas_completado, foto_completado
               FROM recordatorios_programados
               WHERE estado IN ('REALIZADO', 'ENVIADO')
               ORDER BY COALESCE(completado_en, fecha_programada) DESC, id DESC LIMIT 30"""
        )
        for r in _filas_dict(rows_comp):
            recordatorios_completados.append({
                "id": r.get("id"),
                "mensaje": r.get("mensaje"),
                "fecha": str(r.get("fecha_programada") or "")[:10] or None,
                "hora": r.get("hora"),
                "estado": r.get("estado") or "REALIZADO",
                "creado_por": r.get("creado_por"),
                "creado_por_nombre": r.get("creado_por_nombre"),
                "asignado_a": r.get("asignado_a"),
                "asignado_a_id": r.get("asignado_a_id"),
                "tipo_objetivo": r.get("tipo_objetivo"),
                "animal_tag": r.get("animal_tag"),
                "potrero_nombre": r.get("potrero_nombre"),
                "tipo_tarea": r.get("tipo_tarea"),
                "prioridad": r.get("prioridad") or "NORMAL",
                "completado_en": r.get("completado_en"),
                "completado_por": r.get("completado_por"),
                "notas_completado": r.get("notas_completado"),
                "foto_completado": r.get("foto_completado"),
            })
    except Exception:
        logger.error("seccion agenda_recordatorios_completados fallo", exc_info=True)

    out: dict[str, Any] = {
        "dias": dias,
        "eventos": eventos,
        "retiros": retiros,
        "recordatorios": recordatorios,
        "recordatorios_completados": recordatorios_completados,
    }
    if errores:
        out["errores"] = errores
    return out


def datos_badges(db: Database, dias: int = 7) -> dict:
    """Contadores mínimos para los badges de la navegación PWA.

    Un único endpoint liviano (una llamada por polling en vez de 3) con los
    totales que el mayordomo debe ver sin abrir cada vista:
    - agenda:  alertas PENDIENTES con fecha en [hoy, hoy+dias] + retiros activos
    + recordatorios PENDIENTES vencidos/próximos (misma ventana que la vista)
    - repro:   vacas con FEP ≤30d + eco/palpaciones pendientes
    - sanidad: animales en retiro activo (leche/carne)

    Todas las consultas restringen a animales ACTIVOS (regla AGENTS.md).
    """
    errores: dict[str, str] = {}
    hoy = date.today()
    hoy_iso = hoy.isoformat()
    lim = (hoy + timedelta(days=dias)).isoformat()
    lim30 = (hoy + timedelta(days=30)).isoformat()

    agenda = repro = sanidad = recs = 0

    def _cnt_retiros_activos() -> int:
        r = db.query_one(
            """SELECT COUNT(DISTINCT t.animal_id) n FROM tratamientos t
               JOIN animales a ON a.id_animal = t.animal_id
               WHERE a.estado = 'ACTIVO'
               AND ((t.fecha_fin_retiro_leche IS NOT NULL AND t.fecha_fin_retiro_leche >= ?)
                OR (t.fecha_fin_retiro_carne IS NOT NULL AND t.fecha_fin_retiro_carne >= ?))""",
            (hoy_iso, hoy_iso),
        )
        return int(r["n"]) if r else 0

    try:
        r = db.query_one(
            "SELECT COUNT(*) n FROM alertas al LEFT JOIN animales an ON an.id_animal = al.animal_id "
            "WHERE al.estado='PENDIENTE' AND (al.animal_id IS NULL OR an.estado = 'ACTIVO') "
            "AND al.fecha_programada IS NOT NULL AND al.fecha_programada >= ? AND al.fecha_programada <= ?",
            (hoy_iso, lim),
        )
        alertas = int(r["n"]) if r else 0
        retiros = _cnt_retiros_activos()
        # Recordatorios de campo pendientes (vencidos + ventana): misma fuente
        # que datos_agenda, sin duplicar lógica de negocio en la PWA.
        try:
            rr = db.query_one(
                "SELECT COUNT(*) n FROM recordatorios_programados "
                "WHERE estado='PENDIENTE' AND (fecha_programada IS NULL OR fecha_programada <= ?)",
                (lim,),
            )
            recs = int(rr["n"]) if rr else 0
        except Exception:
            recs = 0
        agenda = alertas + retiros + recs
    except Exception as e:
        logger.error("seccion badges_agenda fallo", exc_info=True)
        errores["agenda"] = str(e)

    try:
        retiros = _cnt_retiros_activos()
        c_san = datos_lista_trabajo(db, hoy, usar_cache=True).get("conteos") or {}
        sanidad = retiros + c_san.get("vac_brucelosis", 0)
    except Exception as e:
        logger.error("seccion badges_sanidad fallo", exc_info=True)
        errores["sanidad"] = str(e)

    try:
        r1 = db.query_one(
            """SELECT COUNT(*) n FROM servicios s JOIN animales a ON a.id_animal = s.vaca_id
               WHERE a.estado='ACTIVO' AND s.fep_calculada IS NOT NULL
               AND s.fep_calculada >= ? AND s.fep_calculada <= ?""",
            (hoy_iso, lim30),
        )
        r2 = db.query_one(
            "SELECT COUNT(*) n FROM alertas al LEFT JOIN animales an ON an.id_animal = al.animal_id "
            "WHERE al.estado='PENDIENTE' AND (al.animal_id IS NULL OR an.estado = 'ACTIVO') "
            "AND al.tipo_alerta IN ('ECOGRAFIA','PALPACION') AND al.fecha_programada >= ? AND al.fecha_programada <= ?",
            (hoy_iso, lim),
        )
        repro = int(r1["n"]) if r1 else 0
        repro += int(r2["n"]) if r2 else 0
        c = datos_lista_trabajo(db, hoy, usar_cache=True).get("conteos") or {}
        repro += sum(c.get(k, 0) for k in ("palpar", "secar", "servir", "novillas", "partos", "repetidoras"))
    except Exception as e:
        logger.error("seccion badges_repro fallo", exc_info=True)
        errores["repro"] = str(e)

    out: dict[str, Any] = {"agenda": agenda, "repro": repro, "sanidad": sanidad, "dias": dias,
                           "agenda_tareas": recs}
    if errores:
        out["errores"] = errores
    return out


# ------------------------------------------------------------------ #
# Extracción de Datos Estructurados JSON para Gráficos Vectoriales (PWA)
# ------------------------------------------------------------------ #
def datos_grafico(db: Database, tipo: str, hoy: Optional[date] = None, **kwargs) -> dict[str, Any]:
    """Extrae y estructura los datos para que el cliente PWA dibuje gráficos
    vectoriales interactivos (SVG/HTML) adaptados a los temas CSS sin depender
    de imágenes estáticas del servidor. Mantiene retrocompatibilidad."""
    import statistics
    hoy = hoy or date.today()
    tipo = (tipo or "").strip().lower()

    if tipo == "evolucion":
        meses = kwargs.get("meses", 12)
        periodos = []
        y, m = hoy.year, hoy.month
        for _ in range(meses):
            periodos.append((y, m))
            m -= 1
            if m == 0:
                m, y = 12, y - 1
        periodos.reverse()

        nacimientos, muertes_m, compras, ventas, etiquetas = [], [], [], [], []
        meses_es = ["", "Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]
        for (yy, mm) in periodos:
            desde = date(yy, mm, 1).isoformat()
            hasta = (date(yy + 1, 1, 1) if mm == 12 else date(yy, mm + 1, 1)).isoformat()
            n_nac = db.query_one(
                "SELECT COUNT(*) AS n FROM partos WHERE fecha >= ? AND fecha < ? AND (id_cria IS NULL OR id_cria != vaca_id)",
                (desde, hasta),
            )["n"]
            n_mue = db.query_one(
                "SELECT COUNT(*) AS n FROM muertes WHERE fecha >= ? AND fecha < ?", (desde, hasta)
            )["n"]
            n_compra = db.query_one(
                "SELECT COUNT(*) AS n FROM movimientos WHERE fecha >= ? AND fecha < ? AND UPPER(tipo_movimiento) IN ('COMPRA', 'ENTRADA')",
                (desde, hasta),
            )["n"]
            n_venta = db.query_one(
                "SELECT COUNT(*) AS n FROM movimientos WHERE fecha >= ? AND fecha < ? AND UPPER(tipo_movimiento) IN ('VENTA', 'SALIDA')",
                (desde, hasta),
            )["n"]
            nacimientos.append(n_nac)
            muertes_m.append(n_mue)
            compras.append(n_compra)
            ventas.append(n_venta)
            etiquetas.append(f"{meses_es[mm]} {yy}")

        activos_hoy = db.query_one("SELECT COUNT(*) AS n FROM animales WHERE estado='ACTIVO'")["n"]
        niveles = [0] * len(periodos)
        niveles[-1] = activos_hoy
        for i in range(len(periodos) - 2, -1, -1):
            delta_sig = nacimientos[i + 1] + compras[i + 1] - muertes_m[i + 1] - ventas[i + 1]
            niveles[i] = niveles[i + 1] - delta_sig

        series = []
        for i in range(len(etiquetas)):
            series.append({
                "mes": etiquetas[i],
                "nacimientos": nacimientos[i],
                "compras": compras[i],
                "ventas": ventas[i],
                "muertes": muertes_m[i],
                "inventario": niveles[i],
            })

        return {
            "ok": True,
            "tipo": "evolucion",
            "titulo": "Evolución del Rebaño",
            "subtitulo": f"{len(etiquetas)} meses · inventario final estimado: {niveles[-1]} animales",
            "series": series,
            "totales": {
                "nacimientos": sum(nacimientos),
                "compras": sum(compras),
                "ventas": sum(ventas),
                "muertes": sum(muertes_m),
                "inventario_final": niveles[-1],
            },
        }

    if tipo in ("reproductivo_hato", "reproductivo"):
        hembras = db.query(
            "SELECT id_animal, fecha_nacimiento FROM animales "
            "WHERE estado = 'ACTIVO' AND LOWER(SUBSTR(sexo, 1, 1)) = 'h'"
        )
        n_prenadas = 0
        n_vacias_servidas = 0
        n_nunca_servidas = 0
        for h in hembras:
            fnac = to_date_safe(h["fecha_nacimiento"])
            if fnac and (hoy - fnac).days < 365:
                continue
            ult_serv = db.ultimo_servicio(h["id_animal"])
            if ult_serv is None:
                n_nunca_servidas += 1
                continue
            parto_post = db.query_one(
                "SELECT 1 FROM partos WHERE vaca_id = ? AND fecha >= ?",
                (h["id_animal"], ult_serv["fecha"]),
            )
            if not parto_post:
                n_prenadas += 1
            else:
                n_vacias_servidas += 1

        expuestas = n_prenadas + n_vacias_servidas
        tasa = (n_prenadas / expuestas * 100) if expuestas > 0 else 0.0
        total_hembras = expuestas + n_nunca_servidas

        return {
            "ok": True,
            "tipo": "reproductivo_hato",
            "titulo": "Estado Reproductivo del Hato",
            "subtitulo": f"{total_hembras} hembras activas ≥1 año · Tasa preñez sobre expuestas: {tasa:.1f}%",
            "total_hembras": total_hembras,
            "expuestas": expuestas,
            "tasa_prenez": round(tasa, 1),
            "categorias": [
                {
                    "nombre": "Preñadas (est.)",
                    "n": n_prenadas,
                    "pct": round(n_prenadas / total_hembras * 100, 1) if total_hembras else 0,
                    "color": "var(--verde-marca)",
                },
                {
                    "nombre": "Vacías (servidas)",
                    "n": n_vacias_servidas,
                    "pct": round(n_vacias_servidas / total_hembras * 100, 1) if total_hembras else 0,
                    "color": "#f9a825",
                },
                {
                    "nombre": "Nunca servidas",
                    "n": n_nunca_servidas,
                    "pct": round(n_nunca_servidas / total_hembras * 100, 1) if total_hembras else 0,
                    "color": "#78909c",
                },
            ],
        }

    if tipo in ("ocupacion", "ocupacion_potreros"):
        from .query.helpers import calcular_existencias_potreros_sg
        grupos = calcular_existencias_potreros_sg(db, hoy)
        items = []
        for g in (grupos or []):
            f_ingreso = g.get("fecha_ingreso_reciente")
            d = (hoy - to_date_safe(f_ingreso)).days if f_ingreso and to_date_safe(f_ingreso) else None
            if d is None:
                continue
            color = "#2e7d32" if d <= 3 else ("#f9a825" if d <= 6 else "#c62828")
            sem = "🟢" if d <= 3 else ("🟡" if d <= 6 else "🔴")
            items.append({
                "nombre": g["display"],
                "dias": d,
                "animales": g.get("total", 0),
                "semaforo": sem,
                "color": color,
            })
        items.sort(key=lambda x: -x["dias"])
        return {
            "ok": True,
            "tipo": "ocupacion",
            "titulo": "Ocupación de Potreros (Rotación Voisin)",
            "subtitulo": f"{len(items)} potrero(s) ocupado(s) · Meta Voisin: ≤3 días",
            "meta_dias": 3,
            "potreros": items,
        }

    if tipo in ("aforo", "aforo_potreros"):
        potreros = db.query(
            "SELECT nombre, codigo, tipo_pasto, aforo_kg_m2 FROM potreros "
            "WHERE aforo_kg_m2 IS NOT NULL ORDER BY aforo_kg_m2 DESC"
        )
        items = []
        for p in (potreros or []):
            val = float(p["aforo_kg_m2"])
            items.append({
                "nombre": (p["nombre"] or p["codigo"] or "?"),
                "aforo_kg_m2": val,
                "tipo_pasto": (p["tipo_pasto"] or "Sin dato"),
            })
        prom = sum(it["aforo_kg_m2"] for it in items) / len(items) if items else 0.0
        return {
            "ok": True,
            "tipo": "aforo",
            "titulo": "Aforo de Forraje por Potrero",
            "subtitulo": f"{len(items)} potrero(s) con aforo registrado · Promedio: {prom:.2f} kg/m²",
            "promedio": round(prom, 2),
            "potreros": items,
        }

    if tipo in ("flujo_caja", "flujo"):
        desde = date(hoy.year, 1, 1).isoformat()
        hasta = date(hoy.year, 12, 31).isoformat()
        filas = db.flujo_caja_mensual(desde, hasta)
        items = []
        for f in (filas or []):
            items.append({
                "mes": f["mes"],
                "ingresos": float(f["ingresos"] or 0),
                "egresos": float(f["egresos"] or 0),
                "utilidad": float(f["utilidad"] or 0),
            })
        total_util = sum(it["utilidad"] for it in items)
        return {
            "ok": True,
            "tipo": "flujo_caja",
            "titulo": "Flujo de Caja Mensual",
            "subtitulo": f"{len(items)} mes(es) · Utilidad total del periodo: ${total_util:,.0f}".replace(",", "."),
            "total_utilidad": total_util,
            "meses": items,
        }

    if tipo in ("waterfall_inventario", "waterfall"):
        meses = kwargs.get("meses", 12)
        evol = datos_grafico(db, "evolucion", hoy, meses=meses)
        series = evol.get("series", [])
        if not series:
            return {"ok": True, "tipo": "waterfall_inventario", "inicio": 0, "actual": 0, "pasos": []}
        deltas = [s["nacimientos"] + s["compras"] - s["muertes"] - s["ventas"] for s in series]
        inicio = series[0]["inventario"] - deltas[0]
        niveles = [inicio] + [s["inventario"] for s in series]

        pasos = [{"etiqueta": "Inicio", "tipo": "base", "valor": inicio, "base": 0}]
        for i, s in enumerate(series):
            pasos.append({
                "etiqueta": s["mes"],
                "tipo": "delta",
                "delta": deltas[i],
                "base": min(niveles[i], niveles[i + 1]),
                "valor": abs(deltas[i]),
                "nuevo": niveles[i + 1],
            })
        pasos.append({"etiqueta": "Actual", "tipo": "base", "valor": niveles[-1], "base": 0})

        return {
            "ok": True,
            "tipo": "waterfall_inventario",
            "titulo": "Waterfall de Inventario Mensual",
            "subtitulo": f"{len(series)} meses · balance neto acumulado",
            "inicio": inicio,
            "actual": niveles[-1],
            "pasos": pasos,
        }

    if tipo in ("gmd_hato", "gmd"):
        animales = db.query(
            "SELECT id_animal, tag, sexo, fecha_nacimiento FROM animales WHERE estado='ACTIVO'"
        )
        puntos_h, puntos_m = [], []
        for a in animales:
            pesajes = db.query(
                "SELECT fecha, peso_kg FROM pesajes WHERE animal_id = ? AND peso_kg IS NOT NULL "
                "ORDER BY fecha DESC LIMIT 2", (a["id_animal"],),
            )
            if len(pesajes) < 2:
                continue
            ultimo, anterior = pesajes[0], pesajes[1]
            f1, f2 = to_date_safe(anterior["fecha"]), to_date_safe(ultimo["fecha"])
            fnac = to_date_safe(a["fecha_nacimiento"])
            if not f1 or not f2 or (f2 - f1).days <= 0 or not fnac:
                continue
            gmd = (float(ultimo["peso_kg"]) - float(anterior["peso_kg"])) / (f2 - f1).days
            edad = (f2 - fnac).days
            sexo = (a["sexo"] or "").strip().lower()
            punto = {"tag": a["tag"], "edad_dias": edad, "gmd": round(gmd, 3)}
            if sexo.startswith("h"):
                puntos_h.append(punto)
            elif sexo.startswith("m"):
                puntos_m.append(punto)

        todos = [p["gmd"] for p in (puntos_h + puntos_m)]
        mediana = statistics.median(todos) if todos else 0.0
        negativos = sum(1 for v in todos if v < 0)

        return {
            "ok": True,
            "tipo": "gmd_hato",
            "titulo": "Ganancia Media Diaria del Hato",
            "subtitulo": f"{len(todos)} animales con 2+ pesajes · Mediana: {mediana:.2f} kg/día",
            "mediana": round(mediana, 2),
            "n_negativos": negativos,
            "hembras": puntos_h,
            "machos": puntos_m,
        }

    if tipo in ("composicion_racial", "razas"):
        # Mismo pool de sangre que la lista de la vista Genética: una raza por
        # porción (top 7 + "Otras") y la sangre sin dato aparte, en gris.
        res = _resumen_genetico(db)
        pool = res.get("pool_racial") or []
        sin_dato = float(res.get("pool_sin_dato_pct") or 0.0)
        factor = (100.0 - sin_dato) / 100.0
        items = [{"codigo": p["raza"], "nombre": p["raza"], "n": p["cabezas_portadoras"],
                  "pct": round(p["pct"] * factor, 1), "color": p["color"]} for p in pool[:7]]
        resto = pool[7:]
        if resto:
            items.append({"codigo": "OTRAS", "nombre": f"Otras ({len(resto)} razas)",
                          "n": sum(p["cabezas_portadoras"] for p in resto),
                          "pct": round(sum(p["pct"] for p in resto) * factor, 1), "color": "#90a4ae"})
        if sin_dato > 0:
            items.append({"codigo": "SIN_DATO", "nombre": "Sin dato (desconocida)", "n": None,
                          "pct": round(sin_dato, 1), "color": "#cfd8dc"})
        return {
            "ok": True,
            "tipo": "composicion_racial",
            "titulo": "Pool Genético (% de sangre)",
            "subtitulo": f"{res.get('tipificados', 0)} animales con desglose racial al {hoy.isoformat()}",
            "total": res.get("tipificados", 0),
            "etiqueta_total": "con desglose",
            "items": items,
        }

    if tipo in ("subastas_comparativa", "subastas_tendencia", "subastas"):
        datos = db.obtener_datos_mercado_completos()
        comp = datos.get("comparativa_por_categoria", {}).get("MACHO_GORDO", [])
        prom_nal = next((x["precio_promedio"] for x in comp if x["plaza_key"] == "PROMEDIO_NACIONAL"), None)

        plazas = []
        for it in comp:
            plazas.append({
                "plaza_key": it["plaza_key"],
                "nombre": it["nombre"],
                "distancia": f"{it['distancia_km']}km" if it.get("distancia_km") else "Nacional",
                "precio": it["precio_promedio"],
                "es_local": (it["plaza_key"] == "GRANADA"),
                "es_mejor": it.get("es_mejor_precio", False),
                "tendencia": it.get("tendencia", "ESTABLE"),
                "variacion_pct": it.get("variacion_pct", 0),
            })
        plazas.sort(key=lambda x: x["precio"])
        return {
            "ok": True,
            "tipo": tipo,
            "titulo": "Subastas Ganaderas · Comparativa de Precios ($/kg)",
            "subtitulo": "Macho Gordo en plazas comerciales relevantes",
            "promedio_nacional": prom_nal,
            "plazas": plazas,
        }

    if tipo in ("mapa_potreros", "mapa"):
        # Solo potreros reales/actuales (con geometría WGS84). Los códigos
        # legacy del DBF se conservan por los traslados históricos que los
        # referencian, pero NO son potreros presentes y no deben listarse
        # (mismo criterio que datos_pasturas, el mapa satelital y el PNG).
        potreros = _filas_dict(db.query(
            "SELECT id, nombre, codigo, area_has, tipo_pasto, dias_ocupacion, "
            "dias_reposo, fecha_entrada, fecha_salida FROM potreros "
            f"WHERE {SQL_POTRERO_REAL} ORDER BY nombre"))
        potreros = _enriquecer_rotacion_potreros(db, potreros, hoy)

        items = []
        for p in potreros:
            nom = p["nombre"] or p["codigo"] or str(p["id"])
            n = int(p.get("total_animales") or 0)
            area = p.get("area_has")
            carga = round(n / float(area), 2) if n and area and float(area) > 0 else None
            items.append({
                "id": p["id"],
                "nombre": nom,
                "area_has": area,
                "tipo_pasto": p.get("tipo_pasto"),
                "animales": n,
                "carga_cab_ha": carga,
                "estado": "Ocupado" if n > 0 else "Reposo",
                "estado_rotacion": p.get("estado_rotacion"),
                "dias_ocupacion": p.get("dias_ocupacion"),
                "dias_reposo": p.get("dias_reposo"),
                "semaforo": p.get("semaforo") or ("🟢" if n > 0 else "🌱"),
            })

        # Ocupados primero (más días = más urgente rotar), luego en reposo
        # (más días = más cerca de estar listo para pastoreo).
        def _orden(x):
            ocupado = x["animales"] > 0
            dias = x["dias_ocupacion"] if ocupado else x["dias_reposo"]
            return (0 if ocupado else 1, -(dias if dias is not None else -1))

        items.sort(key=_orden)
        ocupados = sum(1 for x in items if x["animales"] > 0)
        return {
            "ok": True,
            "tipo": "mapa_potreros",
            "titulo": "Mapa y Estado de Potreros",
            "subtitulo": (
                f"{len(items)} potreros reales · {ocupados} ocupados · "
                f"{len(items) - ocupados} en reposo"
            ),
            "potreros": items,
        }

    if tipo in ("carga_animal", "carga"):
        from .query.helpers import calcular_existencias_potreros_sg
        grupos = calcular_existencias_potreros_sg(db, hoy)
        items = []
        for g in (grupos or []):
            area = g.get("area_has")
            tot_anim = g.get("total", 0)
            if area and float(area) > 0:
                carga = tot_anim / float(area)
                items.append({
                    "nombre": g["display"],
                    "carga_ugg_ha": round(carga, 2),
                    "animales": tot_anim,
                    "area_has": area,
                })
        items.sort(key=lambda x: -x["carga_ugg_ha"])
        return {
            "ok": True,
            "tipo": "carga_animal",
            "titulo": "Carga Animal por Potrero (Cab/ha)",
            "subtitulo": f"{len(items)} potreros con área registrada",
            "potreros": items,
        }

    return {
        "ok": False,
        "tipo": tipo,
        "error": f"Tipo de gráfico '{tipo}' no soportado para datos estructurados.",
    }


