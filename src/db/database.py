"""Capa de acceso a datos SQLite para la bitácora de campo zootécnico."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from ..utils import add_days, iso, to_date
from ..integrations.mercado_semilla import FECHAS_SEMILLA_MERCADO, PRECIOS_SEMILLA_HISTORICO
from .models import SCHEMA_SQL, TIPOS_EVENTO_PARTO, TIPOS_EVENTO_SIN_CRIA
from ..engine.genetic_engine import (
    calcular_cruce_absorbente,
    formatear_raza_etiqueta,
    generar_resumen_zootecnico,
    normalizar_nombre_raza,
    parsear_texto_raza,
    porcentaje_a_fraccion,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Fuente única de verdad: "potrero real" y "potrero vigente del animal".
# Un potrero real es físico y actual (tiene polígono WGS84); los demás son
# códigos LEGACY del import DBF que se conservan solo por los traslados
# históricos que los referencian y nunca deben listarse como inventario
# presente. El potrero vigente de un animal es su último traslado (por
# fecha, desempate por id) o, si no tiene, su potrero_id estático.
# ---------------------------------------------------------------------------
# (P2.12) El fallback "sin polígonos" (… OR NOT EXISTS (… geom …)) existe para
# tests y entornos limpios. Si se dejara por FORMA DE DATOS, una DB de producción
# que perdiera todos los polígonos (restore/import malo) resucitaría todos los
# códigos legacy del DBF como potreros presentes. Se gatea por env explícito:
# solo los tests (conftest) activan BITACORA_TEST_MODE=1.
_MODO_TEST = os.environ.get("BITACORA_TEST_MODE") == "1"
_FALLBACK_SIN_GEOM = (
    " OR NOT EXISTS (SELECT 1 FROM potreros WHERE geom_wkt_4326 IS NOT NULL)"
    if _MODO_TEST else ""
)
SQL_POTRERO_REAL = f"(geom_wkt_4326 IS NOT NULL{_FALLBACK_SIN_GEOM})"
SIN_POTRERO_LABEL = "Sin potrero"
# Puntos GPS con precisión peor que esto (ubicación por antena o wifi, p. ej.
# "±1000 m") no se guardan ni se dibujan: tiraban la ruta fuera de la finca.
PRECISION_GPS_MAX_M = 300.0
SQL_GPS_PRECISO = f"(precision_m IS NULL OR precision_m <= {PRECISION_GPS_MAX_M:g})"
# Filtro SQL de partos de verdad (excluye abortos, reabsorciones, etc.).
SQL_PARTO_REAL = "(tipo_evento IS NULL OR tipo_evento NOT IN (" + ", ".join(
    "'" + t + "'" for t in TIPOS_EVENTO_SIN_CRIA) + "))"
ULT_TRASLADO_CTE = (
    "ult_traslado AS ("
    "SELECT animal_id, potrero_destino, fecha, "
    "ROW_NUMBER() OVER (PARTITION BY animal_id ORDER BY fecha DESC, id DESC) AS rn "
    "FROM traslados WHERE potrero_destino IS NOT NULL)"
)
# Expresión del potrero actual de un animal:
# a.potrero_id es la ubicación maestra actual (proveniente de SG hoja.dbf y de los traslados
# registrados en la PWA). Si a.potrero_id es NULL, se recurre a ut.potrero_destino.
POTRERO_ACTUAL_EXPR = "COALESCE(a.potrero_id, ut.potrero_destino)"
# Subconsulta del potrero vigente sin CTE (para filtros puntuales por animal).
POTRERO_VIGENTE_SUBQUERY = (
    "COALESCE(a.potrero_id, "
    "(SELECT potrero_destino FROM traslados "
    "WHERE animal_id = a.id_animal AND potrero_destino IS NOT NULL "
    "ORDER BY fecha DESC, id DESC LIMIT 1))"
)


def potreros_reales_where(alias: str | None = None) -> str:
    """Condición SQL de potrero real, con o sin alias de tabla.
    En producción (con polígonos WGS84 cargados), filtra estrictamente por
    geom_wkt_4326 IS NOT NULL para excluir potreros legacy del DBF.
    En bases de prueba o entornos limpios (BITACORA_TEST_MODE=1) sin geometrías,
    no excluye ninguno (fallback explícito, no por forma de datos — P2.12)."""
    col = f"{alias}.geom_wkt_4326" if alias else "geom_wkt_4326"
    if _MODO_TEST:
        return f"({col} IS NOT NULL OR NOT EXISTS (SELECT 1 FROM potreros WHERE geom_wkt_4326 IS NOT NULL))"
    return f"({col} IS NOT NULL)"


def es_potrero_real(db: "Database", fila_potrero) -> bool:
    """Replica a nivel de fila la semántica de ``SQL_POTRERO_REAL``: real si
    ``geom_wkt_4326`` no es NULL o, solo en modo test, si en la BD no existe
    ningún potrero con geometría (fallback explícito — P2.12)."""
    if fila_potrero is None:
        return False
    try:
        geom = fila_potrero["geom_wkt_4326"]
    except Exception:
        try:
            geom = fila_potrero.get("geom_wkt_4326")  # type: ignore[union-attr]
        except Exception:
            return False
    if geom is not None:
        return True
    if not _MODO_TEST:
        return False
    try:
        hay_geo = db.query_one("SELECT 1 AS x FROM potreros WHERE geom_wkt_4326 IS NOT NULL")
    except Exception:
        return True
    return hay_geo is None


# Mapeo oficial de códigos de técnicos e inseminadores de Software Ganadero a usuarios reales
MAPEO_TECNICOS_SG: dict[str, str] = {
    "01": "Jaime",
    "1": "Jaime",
    "02": "Sebas",
    "2": "Sebas",
    "03": "Histórico (03)",
    "3": "Histórico (03)",
    "04": "Histórico (04)",
    "4": "Histórico (04)",
}



_PREFIJOS_DOCUMENTO = ("factura_", "recibo_")
_RE_CAPTION_DOCUMENTO = re.compile(r"\b(factura|recibo)s?\b", re.IGNORECASE)


def _metros_entre(a: dict, b: dict) -> float:
    dlat = (float(b["lat"]) - float(a["lat"])) * 111320.0
    dlon = (float(b["lon"]) - float(a["lon"])) * 111320.0 * math.cos(math.radians(float(b["lat"])))
    return math.hypot(dlat, dlon)


def potreros_estables_por_punto(pts: list[dict], salto_real_m: float = 25.0) -> list[int]:
    """Para cada punto, el índice del punto que "manda" su potrero.

    Parado junto a una cerca, el GPS se mueve 3-5 m y los puntos caen a uno y
    otro lado (caso real 19-dic: 10 puntos seguidos en CASA ABAJO sin moverse
    del CORRAL). Un tramo en otro potrero solo cuenta como cambio si en ese
    tramo la persona llegó a alejarse al menos `salto_real_m` del último punto
    del potrero donde estaba. Si no, esos puntos se cuentan en el potrero
    anterior: se devuelve el índice de un punto de ese potrero.
    """
    # Tramos de puntos seguidos en el mismo potrero: (nombre, [índices]).
    tramos: list[tuple[str, list[int]]] = []
    for k, pt in enumerate(pts):
        nom = pt.get("potrero_nombre") or "Área Externa"
        if tramos and tramos[-1][0] == nom:
            tramos[-1][1].append(k)
        else:
            tramos.append((nom, [k]))

    dueno = [0] * len(pts)
    actual = None
    ancla = 0  # primer punto del potrero confirmado actual
    ref = 0  # último punto en el potrero confirmado actual
    for nom, idxs in tramos:
        if actual is not None and nom != actual:
            try:
                lejos = max(_metros_entre(pts[ref], pts[k]) for k in idxs) >= salto_real_m
            except (KeyError, TypeError, ValueError):
                lejos = True  # sin coordenadas no se puede filtrar
            if not lejos:
                for k in idxs:
                    dueno[k] = ancla
                continue
        if nom != actual:
            actual = nom
            ancla = idxs[0]
        for k in idxs:
            dueno[k] = ancla
        ref = idxs[-1]
    return dueno


def secuencia_potreros_estable(pts: list[dict], salto_real_m: float = 25.0) -> list[dict[str, Any]]:
    """Potreros visitados en orden, sin el ir y venir del GPS en los linderos."""
    secuencia: list[dict[str, Any]] = []
    ultimo = None
    for k in potreros_estables_por_punto(pts, salto_real_m):
        if k != ultimo:
            secuencia.append({"potrero": pts[k].get("potrero_nombre") or "Área Externa", "hora": pts[k].get("hora")})
            ultimo = k
    return secuencia


def _es_principal(fila) -> int:
    """1 si la foto está marcada como principal del animal (columna nueva:
    filas viejas o consultas sin la columna cuentan como 0)."""
    try:
        return 1 if fila["principal"] == 1 else 0
    except (IndexError, KeyError):
        return 0


def _es_documento_foto(fila) -> bool:
    """True si la fila de ``fotos`` es una factura o un recibo (evidencia de
    gasto/ingreso/leche guardada por la PWA, el correo o Telegram), no una
    foto de un animal."""
    ruta = str(fila["ruta"] or "")
    nombre = os.path.basename(ruta.replace("\\", "/")).lower()
    if nombre.startswith(_PREFIJOS_DOCUMENTO) or nombre.endswith(".pdf"):
        return True
    return bool(_RE_CAPTION_DOCUMENTO.search(str(fila["caption"] or "")))


class Database:
    """Envoltorio de sqlite3 con helpers de resolución tag → id y CRUD."""

    # Tablas de eventos elegibles para el registro de auditoría y el
    # comando /deshacer (excluye animales/potreros/alertas/fotos, que no
    # son "eventos de campo" puntuales en el mismo sentido).
    TABLAS_EVENTOS = (
        "partos", "muertes", "servicios", "celos", "tratamientos",
        "traslados", "destetes", "secados", "pesajes", "movimientos", "condicion_corporal",
        "produccion_leche", "diagnosticos_gestacion", "pluviometria",
        "aforos_historico", "monitoreo_satelital_ndvi", "monitoreo_satelital_lluvia",
        "rondas_campo",
    )

    def __init__(self, path: str = ":memory:"):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        # Ver transaccion() más abajo: cuando está en True, execute()/insert()
        # no commitean por si solos -- se agrupan en un solo COMMIT al final
        # del bloque `with`.
        self._en_transaccion = False
        if path != ":memory:":
            try:
                self.conn.execute("PRAGMA journal_mode = WAL;")
                self.conn.execute("PRAGMA busy_timeout = 10000;")
                self.conn.execute("PRAGMA synchronous = NORMAL;")
            except Exception:
                logger.warning("No se pudo activar WAL/busy_timeout en %s", path, exc_info=True)
            self._migrar_columnas_esenciales()
        try:
            self.conn.execute("PRAGMA foreign_keys = ON;")
        except Exception:
            pass

    def _migrar_columnas_esenciales(self) -> None:
        """Añade columnas nuevas a bases de datos existentes de forma segura e idempotente."""
        try:
            tablas = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "partos" in tablas:
                cols_p = {r[1] for r in self.conn.execute("PRAGMA table_info(partos)").fetchall()}
                if "tipo_evento" not in cols_p:
                    self.conn.execute("ALTER TABLE partos ADD COLUMN tipo_evento TEXT DEFAULT 'PARTO'")
                if "grupo_parto_id" not in cols_p:
                    self.conn.execute("ALTER TABLE partos ADD COLUMN grupo_parto_id INTEGER")
                if "distocia" not in cols_p:
                    self.conn.execute("ALTER TABLE partos ADD COLUMN distocia INTEGER DEFAULT 0")
            if "animales" in tablas:
                cols_a = {r[1] for r in self.conn.execute("PRAGMA table_info(animales)").fetchall()}
                if "hierro" not in cols_a:
                    self.conn.execute("ALTER TABLE animales ADD COLUMN hierro TEXT")
                if "chip" not in cols_a:
                    self.conn.execute("ALTER TABLE animales ADD COLUMN chip TEXT")
                if "color" not in cols_a:
                    self.conn.execute("ALTER TABLE animales ADD COLUMN color TEXT")
                # Marca "va para descarte" (sigue ACTIVO en la finca) y cuartos
                # de la ubre que funcionan (1-4; NULL = sin anotar). Jaime 2026-12-23.
                for col_name, col_type in [("para_descarte", "INTEGER DEFAULT 0"),
                                           ("descarte_motivo", "TEXT"),
                                           ("descarte_fecha", "TEXT"),
                                           ("cuartos_funcionales", "INTEGER")]:
                    if col_name not in cols_a:
                        self.conn.execute(f"ALTER TABLE animales ADD COLUMN {col_name} {col_type}")
            if "conteos_potrero" in tablas:
                # Contar con foto (2027-01-02): modo 'foto' guarda cuántos se
                # contaron (vistos) contra los esperados (total), sin aretes.
                cols_cp = {r[1] for r in self.conn.execute("PRAGMA table_info(conteos_potrero)").fetchall()}
                if "modo" not in cols_cp:
                    self.conn.execute("ALTER TABLE conteos_potrero ADD COLUMN modo TEXT DEFAULT 'lista'")
                if "detectados_ia" not in cols_cp:
                    self.conn.execute("ALTER TABLE conteos_potrero ADD COLUMN detectados_ia INTEGER")
            if "fotos" in tablas:
                cols_f = {r[1] for r in self.conn.execute("PRAGMA table_info(fotos)").fetchall()}
                if "ocr_text" not in cols_f:
                    self.conn.execute("ALTER TABLE fotos ADD COLUMN ocr_text TEXT")
            if "recordatorios_programados" in tablas:
                cols_r = {r[1] for r in self.conn.execute("PRAGMA table_info(recordatorios_programados)").fetchall()}
                for col_name, col_type in [
                    ("creado_por_nombre", "TEXT"),
                    ("asignado_a", "TEXT"),
                    ("asignado_a_id", "INTEGER"),
                    ("tipo_objetivo", "TEXT"),
                    ("animal_tag", "TEXT"),
                    ("potrero_nombre", "TEXT"),
                    ("tipo_tarea", "TEXT"),
                    ("prioridad", "TEXT DEFAULT 'NORMAL'"),
                    ("completado_en", "TEXT"),
                    ("completado_por", "TEXT"),
                    ("completado_por_id", "INTEGER"),
                    ("notas_completado", "TEXT"),
                    ("foto_completado", "TEXT"),
                ]:
                    if col_name not in cols_r:
                        self.conn.execute(f"ALTER TABLE recordatorios_programados ADD COLUMN {col_name} {col_type}")
            if "produccion_leche" in tablas:
                self.conn.execute("CREATE INDEX IF NOT EXISTS idx_produccion_leche_animal_fecha ON produccion_leche(animal_id, fecha)")
            if "condicion_corporal" in tablas:
                cols_cc = {r[1] for r in self.conn.execute("PRAGMA table_info(condicion_corporal)").fetchall()}
                if "creado_en" not in cols_cc:
                    self.conn.execute("ALTER TABLE condicion_corporal ADD COLUMN creado_en TEXT")
                if "registrado_por" not in cols_cc:
                    self.conn.execute("ALTER TABLE condicion_corporal ADD COLUMN registrado_por INTEGER")
                self.conn.execute("CREATE INDEX IF NOT EXISTS idx_condicion_corporal_animal_fecha ON condicion_corporal(animal_id, fecha)")
            if "diagnosticos_gestacion" in tablas:
                cols_dg = {r[1] for r in self.conn.execute("PRAGMA table_info(diagnosticos_gestacion)").fetchall()}
                for col_name, col_type in [
                    ("metodo", "TEXT DEFAULT 'TACTO'"),
                    ("hallazgo", "TEXT"),
                    ("detalle", "TEXT"),
                    ("toro_pajuela", "TEXT"),
                ]:
                    if col_name not in cols_dg:
                        self.conn.execute(f"ALTER TABLE diagnosticos_gestacion ADD COLUMN {col_name} {col_type}")
            if "pajuelas_inventario" in tablas:
                cols_pj = {r[1] for r in self.conn.execute("PRAGMA table_info(pajuelas_inventario)").fetchall()}
                if "estado" not in cols_pj:
                    self.conn.execute("ALTER TABLE pajuelas_inventario ADD COLUMN estado TEXT DEFAULT 'ACTIVO'")
                    self.conn.execute(
                        "UPDATE pajuelas_inventario SET estado = 'INACTIVO' WHERE (fecha_ingreso IS NOT NULL AND fecha_ingreso < '2022-01-01' OR canastilla = 'SG-CANASTA')"
                    )

            # Asegurar existencia de nuevas tablas zootécnicas si la BD ya existía
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS inseminadores (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    nombre TEXT NOT NULL UNIQUE,
                    telefono TEXT,
                    es_usuario_sistema INTEGER DEFAULT 0,
                    user_id INTEGER,
                    activo INTEGER DEFAULT 1,
                    notas TEXT,
                    creado_en TEXT
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS protocolos_iatf (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    nombre TEXT NOT NULL,
                    categoria TEXT DEFAULT 'CARNE_DOBLE_PROPOSITO',
                    descripcion TEXT,
                    duracion_dias INTEGER DEFAULT 10,
                    pasos_json TEXT NOT NULL,
                    activo INTEGER DEFAULT 1
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS lotes_iatf (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    nombre TEXT NOT NULL,
                    protocolo_id INTEGER REFERENCES protocolos_iatf(id),
                    protocolo_nombre TEXT,
                    categoria TEXT,
                    fecha_inicio TEXT NOT NULL,
                    fecha_iatf TEXT NOT NULL,
                    hora_iatf TEXT DEFAULT '08:00',
                    toro_pajuela TEXT,
                    inseminador TEXT,
                    estado TEXT DEFAULT 'EN_CURSO',
                    paso_actual INTEGER DEFAULT 0,
                    historial_pasos_json TEXT,
                    notas TEXT,
                    creado_en TEXT,
                    creado_por INTEGER
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS lote_iatf_animales (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lote_id INTEGER REFERENCES lotes_iatf(id) ON DELETE CASCADE,
                    animal_id INTEGER REFERENCES animales(id_animal),
                    tag TEXT NOT NULL,
                    condicion_corporal REAL,
                    toro_pajuela TEXT,
                    inseminador TEXT,
                    estado_animal TEXT DEFAULT 'SINCRONIZANDO',
                    motivo_exclusion TEXT,
                    servicio_id INTEGER REFERENCES servicios(id),
                    resultado_diagnostico TEXT,
                    fecha_diagnostico TEXT,
                    dias_gestacion INTEGER
                )
            """)
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_inseminadores_nombre ON inseminadores(nombre)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_lotes_iatf_estado ON lotes_iatf(estado)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_lote_iatf_animales_lote ON lote_iatf_animales(lote_id)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_lote_iatf_animales_tag ON lote_iatf_animales(tag)")

            # Composición genética multi-raza y cruces absorbentes
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS composicion_racial (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    animal_id INTEGER NOT NULL,
                    raza TEXT NOT NULL,
                    porcentaje REAL NOT NULL,
                    creado_en TEXT,
                    registrado_por INTEGER,
                    FOREIGN KEY (animal_id) REFERENCES animales(id_animal) ON DELETE CASCADE
                )
            """)
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_composicion_animal ON composicion_racial(animal_id)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_composicion_raza ON composicion_racial(raza)")
            self.conn.commit()
        except Exception:
            logger.warning("Migración de tablas esenciales incompleta", exc_info=True)


    # ------------------------------------------------------------------ #
    # Ciclo de vida y utilidades de bajo nivel
    # ------------------------------------------------------------------ #
    def _asegurar_columna(self, tabla: str, columna: str, tipo: str) -> None:
        """ALTER TABLE ADD COLUMN idempotente; un fallo queda en el log.

        ``tabla``/``columna``/``tipo`` son constantes del código (nunca datos
        de usuario), por eso se interpolan en el DDL."""
        try:
            cols = [r["name"] for r in self.conn.execute(f"PRAGMA table_info({tabla})").fetchall()]
            if cols and columna not in cols:
                self.conn.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {tipo}")
        except Exception:
            logger.warning("Migración: no se pudo añadir %s.%s", tabla, columna, exc_info=True)

    def create_tables(self) -> "Database":
        self._migrar_columnas_esenciales()
        self.conn.executescript(SCHEMA_SQL)
        try:
            self.sembrar_inseminadores_iniciales()
            self.sembrar_protocolos_iatf_iniciales()
        except Exception:
            logger.warning("No se pudieron sembrar inseminadores/protocolos IATF iniciales", exc_info=True)
        # Migración idempotente para columnas añadidas. Cada columna va por
        # separado y con log: antes un ALTER fallido saltaba en silencio los
        # siguientes del mismo bloque.
        for col in ("hierro", "chip", "color"):
            self._asegurar_columna("animales", col, "TEXT")
        self._asegurar_columna("fotos", "ocr_text", "TEXT")
        # Galería por lados (Jaime, 2026-11-30): de qué lado es la foto
        # (IZQ, DER, CARA, ATRAS; NULL = sin lado) y cuál es la principal.
        self._asegurar_columna("fotos", "vista", "TEXT")
        self._asegurar_columna("fotos", "principal", "INTEGER")
        self._asegurar_columna("manejos", "responsable", "TEXT")
        # Mensajes directos uno a uno en el chat del equipo (NULL = canal general).
        self._asegurar_columna("mensajes_equipo", "para_user_id", "INTEGER")
        self._asegurar_columna("mensajes_equipo", "leido_en", "TEXT")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mensajes_equipo_para ON mensajes_equipo(para_user_id, user_id)"
        )
        # Geometria real (WGS84) de potreros, importada desde el proyecto QGIS
        # de la finca (ver docs/PLAN_GEO_SATELITAL_6.2_8.2.md, Fase B).
        self._asegurar_columna("potreros", "geom_wkt_4326", "TEXT")
        self._asegurar_columna("potreros", "centroide_lat", "REAL")
        self._asegurar_columna("potreros", "centroide_lon", "REAL")
        # Lote de ordeño (engine/lactancia.py): 1 sí, 0 no, NULL automático.
        self._asegurar_columna("potreros", "ordeno", "INTEGER")
        # Columnas de auditoría (quién y cuándo registró cada evento) para
        # poder listar y deshacer registros equivocados (comando /deshacer).
        # Las tablas creadas antes de esta migración no tenían estas columnas.
        for tabla in self.TABLAS_EVENTOS:
            self._asegurar_columna(tabla, "creado_en", "TEXT")
            self._asegurar_columna(tabla, "registrado_por", "INTEGER")
        # tipo_evento/grupo_parto_id: catálogo de tipo de evento reproductivo
        # (Parto/Gemelar/Aborto/Reabsorción/Momificación/Maceración/Muerte
        # fetal, ver TIPOS_EVENTO_PARTO). Backfill de filas preexistentes con
        # la misma regla que antes se usaba solo para inferir "ABORTO" en el
        # dashboard/exportador (id_cria IS NULL AND estado_cria='MUERTO'), y
        # detección de gemelares ya anotados a mano en notas.
        try:
            cols = [r["name"] for r in self.conn.execute("PRAGMA table_info(partos)").fetchall()]
            if "tipo_evento" not in cols:
                self.conn.execute("ALTER TABLE partos ADD COLUMN tipo_evento TEXT DEFAULT 'PARTO'")
            if "grupo_parto_id" not in cols:
                self.conn.execute("ALTER TABLE partos ADD COLUMN grupo_parto_id INTEGER")
            if "distocia" not in cols:
                self.conn.execute("ALTER TABLE partos ADD COLUMN distocia INTEGER DEFAULT 0")
            # Backfill: partos históricos cuya nota ya decía distocia/parto
            # difícil (el campo no existía cuando se registraron).
            self.conn.execute(
                "UPDATE partos SET distocia = 1 "
                "WHERE COALESCE(distocia, 0) = 0 "
                "AND COALESCE(tipo_evento, 'PARTO') IN ('PARTO', 'GEMELAR') "
                "AND notas IS NOT NULL "
                "AND (UPPER(notas) LIKE '%DISTOC%' OR UPPER(notas) LIKE '%PARTO DIFICIL%' "
                "OR UPPER(notas) LIKE '%PARTO DIFÍCIL%' OR UPPER(notas) LIKE '%HUBO QUE SACAR%' "
                "OR UPPER(notas) LIKE '%TUVIMOS QUE SACAR%')"
            )
            self.conn.execute(
                "UPDATE partos SET tipo_evento = 'ABORTO' "
                "WHERE tipo_evento IS NULL AND id_cria IS NULL AND UPPER(COALESCE(estado_cria, '')) = 'MUERTO'"
            )
            self.conn.execute(
                "UPDATE partos SET tipo_evento = 'GEMELAR' "
                "WHERE tipo_evento IS NULL AND notas IS NOT NULL "
                "AND (UPPER(notas) LIKE '%GEMEL%' OR UPPER(notas) LIKE '%MELLIZ%')"
            )
            self.conn.execute("UPDATE partos SET tipo_evento = 'PARTO' WHERE tipo_evento IS NULL")
        except Exception:
            pass
        # Saneamiento idempotente de autorreferencias corruptas
        try:
            self.conn.execute("UPDATE animales SET madre_id = NULL WHERE madre_id = id_animal")
            self.conn.execute("UPDATE animales SET padre_id = NULL WHERE padre_id = id_animal")
            self.conn.execute("DELETE FROM partos WHERE vaca_id = id_cria AND vaca_id IS NOT NULL")
        except Exception as e:
            logger.error("Error en saneamiento de autorreferencias en create_tables: %s", e, exc_info=True)
        try:
            self.vincular_fotos_huerfanas()
        except Exception as e:
            logger.error("Error en vincular_fotos_huerfanas durante create_tables: %s", e, exc_info=True)
        # Saneamiento de animales en potreros históricos que tienen un homónimo vigente (ej. OLEGARIO II 17 -> B02)
        try:
            self.conn.execute("""
                UPDATE animales
                SET potrero_id = (
                    SELECT p2.id FROM potreros p1
                    JOIN potreros p2 ON UPPER(TRIM(p1.nombre)) = UPPER(TRIM(p2.nombre))
                    WHERE p1.id = animales.potrero_id
                      AND (p1.codigo GLOB '[0-9][0-9]' OR p1.codigo GLOB '[0-9]')
                      AND NOT (p2.codigo GLOB '[0-9][0-9]' OR p2.codigo GLOB '[0-9]')
                    ORDER BY CASE WHEN p2.geom_wkt_4326 IS NOT NULL THEN 0 ELSE 1 END, p2.id DESC
                    LIMIT 1
                )
                WHERE potrero_id IN (
                    SELECT id FROM potreros WHERE codigo GLOB '[0-9][0-9]' OR codigo GLOB '[0-9]'
                ) AND (fecha_nacimiento >= '2019-01-01' OR tag = 'JA457')
            """)
            self.conn.execute("""
                UPDATE animales SET estado = 'ACTIVO' WHERE tag = 'JA457' AND estado = 'HISTORICO'
            """)
        except Exception as e:
            logger.error("Error en saneamiento de potreros de animales en create_tables: %s", e, exc_info=True)
        try:
            self.marcar_historicos_sg()
        except Exception as e:
            logger.error("Error en marcar_historicos_sg durante create_tables: %s", e, exc_info=True)
        try:
            self.marcar_pajuelas_historicas_inactivas()
        except Exception as e:
            logger.error("Error en marcar_pajuelas_historicas_inactivas durante create_tables: %s", e, exc_info=True)
        self.conn.commit()
        return self

    def close(self) -> None:
        self.conn.close()

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        cur = self.conn.execute(sql, params)
        if not self._en_transaccion:
            self.conn.commit()
        return cur

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple = ()) -> Optional[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchone()

    def insert(self, tabla: str, datos: dict) -> int:
        """Inserta una fila descartando claves None y devuelve el id generado."""
        datos = {k: v for k, v in datos.items() if v is not None}
        if not datos:
            raise ValueError("No hay datos para insertar")
        cols = ", ".join(datos.keys())
        marks = ", ".join("?" for _ in datos)
        cur = self.conn.execute(
            f"INSERT INTO {tabla} ({cols}) VALUES ({marks})", tuple(datos.values())
        )
        if not self._en_transaccion:
            self.conn.commit()
        return cur.lastrowid

    @contextmanager
    def transaccion(self):
        """Agrupa varias escrituras (vía execute()/insert()) en una sola
        transacción SQLite -- todo o nada, con un solo COMMIT al final en
        vez de uno por cada llamada.

        Pensado para procesos batch como el import de Software Ganadero
        (~1500+ registros, cada uno con su propio registrar_animal()):
        sin esto, cada registro se commitea por separado, y un lector
        concurrente (ej. el Tablero de la PWA) que consulte justo a mitad
        del import ve un conteo de animales genuinamente parcial -- no es
        un glitch de la UI, es el estado real de la tabla en ese instante.
        Anidable (si ya se está dentro de una transacción, no abre otra)."""
        if self._en_transaccion:
            yield self
            return
        self._en_transaccion = True
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            yield self
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            self._en_transaccion = False

    def count(self, tabla: str) -> int:
        row = self.query_one(f"SELECT COUNT(*) AS n FROM {tabla}")
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------------ #
    # Resolución de identificadores
    # ------------------------------------------------------------------ #
    def animal_id(self, tag) -> Optional[int]:
        if tag is None:
            return None
        t = str(tag).strip()
        if not t:
            return None
        row = self.query_one(
            "SELECT id_animal FROM animales WHERE tag = ? OR UPPER(tag) = UPPER(?) LIMIT 1", (t, t)
        )
        if row:
            return int(row["id_animal"])

        # Intentar coincidencia normalizada (sin guiones ni espacios)
        t_clean = t.upper().replace("-", "").replace(" ", "").replace(".", "")
        row = self.query_one(
            """
            SELECT id_animal FROM animales
            WHERE REPLACE(REPLACE(REPLACE(UPPER(tag), '-', ''), ' ', ''), '.', '') = ?
               OR UPPER(nombre) = UPPER(?)
            LIMIT 1
            """,
            (t_clean, t),
        )
        return int(row["id_animal"]) if row else None

    def resolve_animal(self, tag_or_id, crear: bool = False, **campos) -> Optional[int]:
        """Devuelve el id_animal a partir de un tag (o id ya resuelto)."""
        if isinstance(tag_or_id, int) and not isinstance(tag_or_id, bool):
            return tag_or_id
        tag = str(tag_or_id).strip() if tag_or_id is not None else ""
        if tag == "":
            return None
        aid = self.animal_id(tag)
        if aid is None and crear:
            datos = {"tag": tag, **campos}
            # Los animales creados sin estado explícito (ej. crías de partos
            # registrados por Telegram) se consideran ACTIVOS por defecto.
            if "estado" not in datos:
                datos["estado"] = "ACTIVO"
            aid = self.insert("animales", datos)
        return aid

    def get_animal(self, tag_or_id) -> Optional[sqlite3.Row]:
        aid = self.resolve_animal(tag_or_id)
        if aid is None:
            return None
        return self.query_one("SELECT * FROM animales WHERE id_animal = ?", (aid,))

    def renombrar_animal(self, tag_viejo, tag_nuevo) -> Optional[int]:
        """Cambia el tag de un animal ya existente (ej. al pasar de código
        temporal a chapeta definitiva), conservando su id_animal y por lo
        tanto todo su historial ya registrado."""
        aid = self.animal_id(tag_viejo)
        if aid is None:
            return None
        nuevo = str(tag_nuevo).strip()
        if not nuevo or self.animal_id(nuevo) is not None:
            return None
        with self.transaccion():
            self.execute("UPDATE animales SET tag = ? WHERE id_animal = ?", (nuevo, aid))
            self.execute("UPDATE fotos SET tag = ? WHERE animal_id = ? OR tag = ?", (nuevo, aid, str(tag_viejo).strip()))
        return aid

    def rectificar_tag_animal(
        self,
        tag_actual: str,
        tag_nuevo: str,
        fusionar_si_existe: bool = False,
        usuario_id: Optional[int] = None,
    ) -> dict:
        """Proceso especial para rectificar o corregir el arete/número de un animal
        (ej. cuando leen mal la chapeta en campo: anotaron JA83 pero era JA88).

        Si tag_nuevo no existe en la base:
            Renombra el animal conservando su id_animal y todo su historial.
        Si tag_nuevo ya existe en la base y fusionar_si_existe es False:
            Devuelve un diagnóstico con los datos de ambos animales para que el
            usuario decida y confirme la fusión.
        Si tag_nuevo ya existe y fusionar_si_existe es True:
            Transfiere atómicamente todos los eventos (partos, servicios, celos,
            tratamientos, traslados, pesajes, destetes, secados, leche, fotos,
            parentesco) hacia el animal real (tag_nuevo) y retira el registro erróneo.
        """
        tag_act = str(tag_actual or "").strip()
        tag_nv = str(tag_nuevo or "").strip()
        if not tag_act or not tag_nv:
            return {"ok": False, "error": "Debe proporcionar el tag actual y el nuevo tag."}

        if tag_act.upper() == tag_nv.upper():
            return {"ok": False, "error": "El nuevo número de arete es idéntico al actual."}

        aid_origen = self.animal_id(tag_act)
        if aid_origen is None:
            return {"ok": False, "error": f"No se encontró ningún animal con el arete '{tag_act}'."}

        animal_origen = self.get_animal(aid_origen)
        aid_destino = self.animal_id(tag_nv)

        # Caso 1: El nuevo arete está libre -> renombramiento directo
        if aid_destino is None:
            with self.transaccion():
                self.execute("UPDATE animales SET tag = ? WHERE id_animal = ?", (tag_nv, aid_origen))
                self.execute("UPDATE fotos SET tag = ? WHERE animal_id = ? OR tag = ?", (tag_nv, aid_origen, tag_act))
                self.execute("UPDATE lote_iatf_animales SET tag = ? WHERE animal_id = ?", (tag_nv, aid_origen))
                nota_rect = f"\n[Rectificación arete: {tag_act} -> {tag_nv} (usuario {usuario_id or 'OWNER'})]"
                self.execute("UPDATE animales SET notas = COALESCE(notas, '') || ? WHERE id_animal = ?", (nota_rect, aid_origen))
            return {
                "ok": True,
                "accion": "renombrado",
                "tag_anterior": tag_act,
                "tag_nuevo": tag_nv,
                "id_animal": aid_origen,
                "mensaje": f"Arete rectificado exitosamente: '{tag_act}' ahora es '{tag_nv}'. Todo el historial de eventos se conservó intacto.",
            }

        # Caso 2: El nuevo arete ya existe en la base de datos
        animal_destino = self.get_animal(aid_destino)

        def _contar_eventos(aid: int, tag_str: str) -> int:
            total = 0
            tablas_cols = [
                ("partos", "vaca_id"), ("partos", "id_cria"),
                ("muertes", "animal_id"), ("servicios", "vaca_id"),
                ("celos", "vaca_id"), ("tratamientos", "animal_id"),
                ("traslados", "animal_id"), ("destetes", "animal_id"),
                ("destetes", "madre_id"), ("secados", "animal_id"),
                ("pesajes", "animal_id"), ("movimientos", "animal_id"),
                ("condicion_corporal", "animal_id"), ("produccion_leche", "animal_id"),
                ("diagnosticos_gestacion", "vaca_id"), ("alertas", "animal_id"),
                ("lote_iatf_animales", "animal_id"), ("pausas_ordeno", "animal_id"),
                ("finanzas", "animal_id"),
            ]
            for tabla, col in tablas_cols:
                try:
                    r = self.conn.execute(f"SELECT COUNT(*) AS c FROM {tabla} WHERE {col} = ?", (aid,)).fetchone()
                    total += (r[0] if r else 0)
                except Exception:
                    pass
            try:
                r = self.conn.execute("SELECT COUNT(*) AS c FROM fotos WHERE animal_id = ? OR tag = ?", (aid, tag_str)).fetchone()
                total += (r[0] if r else 0)
            except Exception:
                pass
            return total

        ev_origen = _contar_eventos(aid_origen, tag_act)
        ev_destino = _contar_eventos(aid_destino, tag_nv)

        if not fusionar_si_existe:
            return {
                "ok": False,
                "requiere_confirmacion_fusion": True,
                "tag_actual": tag_act,
                "tag_nuevo": tag_nv,
                "origen": {
                    "id": aid_origen,
                    "tag": tag_act,
                    "nombre": animal_origen["nombre"] if animal_origen else None,
                    "estado": animal_origen["estado"] if animal_origen else None,
                    "eventos": ev_origen,
                },
                "destino": {
                    "id": aid_destino,
                    "tag": tag_nv,
                    "nombre": animal_destino["nombre"] if animal_destino else None,
                    "estado": animal_destino["estado"] if animal_destino else None,
                    "eventos": ev_destino,
                },
                "mensaje": (
                    f"El animal '{tag_nv}' ya existe en el sistema ({ev_destino} eventos). "
                    f"¿Desea fusionar todos los eventos de '{tag_act}' ({ev_origen} eventos) "
                    f"hacia '{tag_nv}' y eliminar el registro erróneo '{tag_act}'?"
                ),
            }

        # Caso 3: Fusión confirmada por el usuario
        with self.transaccion():
            # Transferir todos los eventos zootécnicos
            self.execute("UPDATE partos SET vaca_id = ? WHERE vaca_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE partos SET id_cria = ? WHERE id_cria = ?", (aid_destino, aid_origen))
            self.execute("UPDATE muertes SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE servicios SET vaca_id = ? WHERE vaca_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE servicios SET toro_pajilla = ? WHERE UPPER(TRIM(toro_pajilla)) = ?", (tag_nv, tag_act.upper()))
            self.execute("UPDATE celos SET vaca_id = ? WHERE vaca_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE tratamientos SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE traslados SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE destetes SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE destetes SET madre_id = ? WHERE madre_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE secados SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE pesajes SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE movimientos SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE condicion_corporal SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE produccion_leche SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE alertas SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE diagnosticos_gestacion SET vaca_id = ? WHERE vaca_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE fotos SET animal_id = ?, tag = ? WHERE animal_id = ? OR tag = ?", (aid_destino, tag_nv, aid_origen, tag_act))
            self.execute("UPDATE animales SET madre_id = ? WHERE madre_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE animales SET padre_id = ? WHERE padre_id = ?", (aid_destino, aid_origen))
            # lote_iatf_animales tiene FK sin CASCADE: sin reasignarla, el
            # DELETE final fallaba (foreign_keys=ON) si el animal estuvo en
            # un lote IATF y la fusión entera se revertía.
            self.execute("UPDATE lote_iatf_animales SET animal_id = ?, tag = ? WHERE animal_id = ?",
                         (aid_destino, tag_nv, aid_origen))
            self.execute("UPDATE pausas_ordeno SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            self.execute("UPDATE finanzas SET animal_id = ? WHERE animal_id = ?", (aid_destino, aid_origen))
            # Composición racial (FK con CASCADE): se conserva la del origen
            # solo si el destino no tiene una propia; si no, se perdía en el DELETE.
            tiene_comp = self.query_one(
                "SELECT 1 AS ok FROM composicion_racial WHERE animal_id = ? LIMIT 1", (aid_destino,)
            )
            if not tiene_comp:
                self.execute("UPDATE composicion_racial SET animal_id = ? WHERE animal_id = ?",
                             (aid_destino, aid_origen))
            try:
                self.execute("DELETE FROM consultas_animal WHERE animal_id = ?", (aid_origen,))
            except Exception:
                pass

            # Completar atributos vacíos en destino con lo que tenía origen si aplica
            if animal_origen:
                self.execute("""
                    UPDATE animales SET
                        potrero_id = COALESCE(potrero_id, ?),
                        hierro = COALESCE(hierro, ?),
                        chip = COALESCE(chip, ?),
                        color = COALESCE(color, ?)
                    WHERE id_animal = ?
                """, (animal_origen["potrero_id"], animal_origen["hierro"], animal_origen["chip"], animal_origen["color"], aid_destino))

            # Registro de auditoría en destino
            nota_fusion = f"\n[Fusión por rectificación de chapeta: {tag_act} -> {tag_nv} ({ev_origen} eventos transferidos)]"
            self.execute("UPDATE animales SET notas = COALESCE(notas, '') || ? WHERE id_animal = ?", (nota_fusion, aid_destino))

            # Eliminar registro origen duplicado/erróneo
            self.execute("DELETE FROM animales WHERE id_animal = ?", (aid_origen,))

        return {
            "ok": True,
            "accion": "fusionado",
            "tag_anterior": tag_act,
            "tag_nuevo": tag_nv,
            "id_animal": aid_destino,
            "eventos_transferidos": ev_origen,
            "mensaje": f"Se rectificó la chapeta: todos los eventos registrados bajo '{tag_act}' fueron transferidos al animal '{tag_nv}', y el registro erróneo '{tag_act}' fue eliminado.",
        }

    def potrero_id(self, codigo_o_nombre) -> Optional[int]:
        if codigo_o_nombre is None or codigo_o_nombre == "":
            return None
        v = str(codigo_o_nombre).strip()
        # 1. Búsqueda exacta por código (ej. 'B02', 'C06', '17')
        row_cod = self.query_one(
            "SELECT id FROM potreros WHERE UPPER(TRIM(codigo)) = UPPER(TRIM(?)) ORDER BY id DESC LIMIT 1",
            (v,),
        )
        if row_cod:
            return int(row_cod["id"])
        # 2. Búsqueda por nombre: priorizar potreros vigentes/georreferenciados sobre
        # lotes numéricos históricos de SG (01..23) que puedan compartir el mismo nombre.
        row = self.query_one(
            """
            SELECT id FROM potreros
            WHERE UPPER(TRIM(nombre)) = UPPER(TRIM(?))
            ORDER BY
                CASE WHEN geom_wkt_4326 IS NOT NULL THEN 0 ELSE 1 END,
                CASE WHEN codigo GLOB '[0-9][0-9]' OR codigo GLOB '[0-9]' THEN 1 ELSE 0 END,
                id DESC
            LIMIT 1
            """,
            (v,),
        )
        return int(row["id"]) if row else None

    def resolve_potrero(self, codigo_o_nombre, crear: bool = False, **campos) -> Optional[int]:
        if isinstance(codigo_o_nombre, int) and not isinstance(codigo_o_nombre, bool):
            return codigo_o_nombre
        if codigo_o_nombre in (None, ""):
            return None
        pid = self.potrero_id(codigo_o_nombre)
        if pid is None and crear:
            pid = self.insert("potreros", {"nombre": str(codigo_o_nombre).strip(), **campos})
        return pid

    # ------------------------------------------------------------------ #
    # Registro de entidades (aceptan tags y resuelven a ids)
    # ------------------------------------------------------------------ #
    def registrar_animal(self, tag, nombre=None, sexo=None, raza=None,
                         fecha_nacimiento=None, madre_tag=None, padre_tag=None,
                         potrero=None, estado=None, notas=None, hierro=None,
                         chip=None, color=None) -> int:
        tag_str = str(tag).strip()
        existente = self.animal_id(tag_str)

        madre_id = self.resolve_animal(madre_tag) if madre_tag else None
        padre_id = self.resolve_animal(padre_tag) if padre_tag else None
        potrero_id = self.resolve_potrero(potrero) if potrero else None

        # Evitar autorreferencias (un animal no puede ser su propio padre ni madre)
        if madre_tag and str(madre_tag).strip().upper() == tag_str.upper():
            madre_id = None
        if padre_tag and str(padre_tag).strip().upper() == tag_str.upper():
            padre_id = None
        if existente is not None:
            if madre_id == existente:
                madre_id = None
            if padre_id == existente:
                padre_id = None

        campos = dict(
            nombre=nombre, sexo=sexo, raza=raza,
            fecha_nacimiento=iso(fecha_nacimiento), madre_id=madre_id,
            padre_id=padre_id, potrero_id=potrero_id, estado=estado, notas=notas,
            hierro=hierro, chip=chip, color=color,
        )
        if existente is not None:
            sets = ", ".join(f"{k} = ?" for k, v in campos.items() if v is not None)
            vals = tuple(v for v in campos.values() if v is not None)
            if vals:
                self.execute(
                    f"UPDATE animales SET {sets} WHERE id_animal = ?", vals + (existente,)
                )
            return existente
        return self.insert("animales", {"tag": tag_str, **campos})

    def marcar_descarte(self, tag, para_descarte: bool, motivo=None, fecha=None) -> None:
        """Marca o quita "va para descarte". El animal sigue ACTIVO: es solo un
        aviso para venderlo/sacarlo más adelante (la salida real es Venta/Baja).
        Al marcar se guarda la fecha (hoy si no viene); al quitar se borran
        motivo y fecha."""
        aid = self.animal_id(str(tag).strip())
        if aid is None:
            raise ValueError(f"No existe el animal {tag}")
        if para_descarte:
            previo = self.query_one(
                "SELECT para_descarte, descarte_fecha FROM animales WHERE id_animal = ?", (aid,))
            if not fecha:
                fecha = (previo["descarte_fecha"] if previo and previo["para_descarte"] and previo["descarte_fecha"]
                         else date.today().isoformat())
            motivo = (str(motivo).strip() or None) if motivo is not None else None
            self.execute(
                "UPDATE animales SET para_descarte = 1, descarte_motivo = ?, descarte_fecha = ? WHERE id_animal = ?",
                (motivo, iso(fecha), aid))
        else:
            self.execute(
                "UPDATE animales SET para_descarte = 0, descarte_motivo = NULL, descarte_fecha = NULL WHERE id_animal = ?",
                (aid,))

    def fijar_cuartos(self, tag, cuartos) -> None:
        """Cuartos de la ubre que funcionan (1-4). None/'' = sin anotar."""
        aid = self.animal_id(str(tag).strip())
        if aid is None:
            raise ValueError(f"No existe el animal {tag}")
        valor = None
        if cuartos not in (None, ""):
            valor = int(cuartos)
            if valor < 1 or valor > 4:
                raise ValueError("Los cuartos deben ser 1, 2, 3 o 4")
        self.execute("UPDATE animales SET cuartos_funcionales = ? WHERE id_animal = ?", (valor, aid))

    # ------------------------------------------------------------------ #
    # Composición genética, multi-raza y cruces absorbentes
    # ------------------------------------------------------------------ #
    def obtener_composicion_racial(self, tag_or_id: Any) -> list[dict]:
        """Obtiene la lista de razas y porcentajes de un animal con su fracción zootécnica.
        Si no tiene registros en la tabla composicion_racial, infiere desde animales.raza."""
        aid = self.resolve_animal(tag_or_id)
        if aid is None:
            return []
        filas = self.query(
            "SELECT raza, porcentaje FROM composicion_racial WHERE animal_id = ? ORDER BY porcentaje DESC",
            (aid,)
        )
        if filas:
            res = []
            es_f1 = (len(filas) == 2 and all(abs(float(r["porcentaje"]) - 50.0) <= 0.5 for r in filas))
            for r in filas:
                pct = float(r["porcentaje"])
                raza = r["raza"]
                frac = porcentaje_a_fraccion(pct)
                if frac == "1/2" and es_f1:
                    frac = "1/2 o F1"
                res.append({
                    "raza": raza,
                    "porcentaje": pct,
                    "fraccion": frac,
                    "etiqueta": formatear_raza_etiqueta(raza, pct, es_f1=es_f1),
                })
            return res

        # Si no hay filas en composicion_racial, mirar animales.raza
        row_an = self.query_one("SELECT raza FROM animales WHERE id_animal = ?", (aid,))
        if row_an and row_an["raza"]:
            return parsear_texto_raza(row_an["raza"])
        return []

    def guardar_composicion_racial(
        self,
        tag_or_id: Any,
        composicion: list[dict],
        registrado_por: Optional[int] = None,
        actualizar_string_raza: bool = True,
    ) -> bool:
        """Guarda la composición racial de un animal.
        Reemplaza los registros previos en composicion_racial y actualiza animales.raza
        con la nomenclatura zootécnica estándar (ej: '1/2 Brahman + 1/2 Romosinuano')."""
        aid = self.resolve_animal(tag_or_id)
        if aid is None or not composicion:
            return False

        # Agrupar por raza normalizada ("Holstein" + "Holstein Negro" = una fila)
        agregada: dict[str, float] = {}
        for c in composicion:
            raza = normalizar_nombre_raza(c.get("raza") or "Sin Raza")
            agregada[raza] = agregada.get(raza, 0.0) + float(c.get("porcentaje") or 0.0)
        suma = sum(agregada.values())
        if suma <= 0 or suma > 105.0:
            return False

        # Solo se reescala un redondeo (95-105). Una suma menor (ej. SG con
        # 4 casillas que suman 75%) no se infla: el faltante es "Desconocida".
        if suma >= 95.0:
            factor = 100.0 / suma if abs(suma - 100.0) > 0.01 else 1.0
        else:
            factor = 1.0
            agregada["Desconocida"] = agregada.get("Desconocida", 0.0) + (100.0 - suma)

        ahora = self._ahora()
        with self.transaccion():
            self.execute("DELETE FROM composicion_racial WHERE animal_id = ?", (aid,))
            limpias = []
            for raza, pct in sorted(agregada.items(), key=lambda x: x[1], reverse=True):
                pct_norm = round(pct * factor, 2)
                if pct_norm > 0:
                    self.execute(
                        "INSERT INTO composicion_racial (animal_id, raza, porcentaje, creado_en, registrado_por) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (aid, raza, pct_norm, ahora, registrado_por)
                    )
                    limpias.append({"raza": raza, "porcentaje": pct_norm})

            if actualizar_string_raza and limpias:
                resumen = generar_resumen_zootecnico(limpias)
                self.execute("UPDATE animales SET raza = ? WHERE id_animal = ?", (resumen, aid))

        return True

    def calcular_composicion_cruce_animales(
        self,
        madre_tag_or_id: Any,
        padre_tag_or_id_o_codigo: Any,
    ) -> tuple[list[dict], str]:
        """Calcula el cruce absorbente entre madre y padre/pajuela."""
        comp_m = self.obtener_composicion_racial(madre_tag_or_id) if madre_tag_or_id else []
        comp_p = self._composicion_padre(padre_tag_or_id_o_codigo)
        comp_cria = calcular_cruce_absorbente(comp_m, comp_p)
        resumen = generar_resumen_zootecnico(comp_cria)
        return comp_cria, resumen

    def _pajuela_raza(self, codigo: Any) -> Optional[str]:
        """Raza registrada en el inventario de pajuelas para un código de toro."""
        if codigo is None or not str(codigo).strip():
            return None
        row = self.query_one(
            "SELECT raza FROM pajuelas_inventario WHERE UPPER(codigo_toro) = UPPER(?) LIMIT 1",
            (str(codigo).strip(),),
        )
        return row["raza"] if row and row["raza"] else None

    def _es_codigo_pajuela(self, codigo: Any) -> bool:
        """True si el código es una pajuela del inventario y NO un animal del hato."""
        if codigo is None or not str(codigo).strip():
            return False
        if self.resolve_animal(codigo) is not None:
            return False
        return self.query_one(
            "SELECT 1 AS ok FROM pajuelas_inventario WHERE UPPER(codigo_toro) = UPPER(?) LIMIT 1",
            (str(codigo).strip(),),
        ) is not None

    def _composicion_padre(self, padre: Any) -> list[dict]:
        """Composición del padre: animal del hato (con su composición o raza) y,
        si no la tiene, la raza de la pajuela con ese código; si no es ni
        animal ni pajuela, el texto se interpreta como raza ("Brahman")."""
        if padre is None or not str(padre).strip():
            return []
        pid = self.resolve_animal(padre)
        if pid is not None:
            comp = self.obtener_composicion_racial(pid)
            if comp:
                return comp
            fila = self.get_animal(pid)
            raza_paj = self._pajuela_raza(fila["tag"] if fila else padre)
            return parsear_texto_raza(raza_paj) if raza_paj else []
        raza_paj = self._pajuela_raza(padre)
        if raza_paj:
            return parsear_texto_raza(raza_paj)
        return parsear_texto_raza(str(padre).strip())

    def _aplicar_cruce_absorbente_cria(
        self,
        id_cria: int,
        madre_id: Optional[int],
        padre_id: Any,  # id del toro o código de pajuela
        registrado_por: Optional[int] = None,
    ) -> None:
        """Si la cría no tiene composición racial registrada en composicion_racial,
        calcula la herencia a partir de los padres y la guarda automáticamente."""
        if not id_cria:
            return
        existentes = self.query_one(
            "SELECT id FROM composicion_racial WHERE animal_id = ? LIMIT 1", (id_cria,)
        )
        if existentes:
            return

        # Solo con ambos progenitores de composición conocida: con uno solo,
        # la mitad de la cría sería "Desconocida" y es mejor no inventarla.
        comp_m = self.obtener_composicion_racial(madre_id) if madre_id else []
        comp_p = self._composicion_padre(padre_id)
        if not comp_m or not comp_p:
            return
        comp_cria = calcular_cruce_absorbente(comp_m, comp_p)
        if comp_cria:
            self.guardar_composicion_racial(id_cria, comp_cria, registrado_por=registrado_por)

    def registrar_potrero(self, nombre=None, codigo=None, area_has=None,
                          tipo_pasto=None, aforo_kg_m2=None, fecha_entrada=None,
                          fecha_salida=None, dias_reposo=None,
                          dias_ocupacion=None, geom_wkt_4326=None,
                          centroide_lat=None, centroide_lon=None) -> int:
        return self.insert("potreros", dict(
            nombre=nombre, codigo=codigo, area_has=area_has, tipo_pasto=tipo_pasto,
            aforo_kg_m2=aforo_kg_m2, fecha_entrada=iso(fecha_entrada),
            fecha_salida=iso(fecha_salida), dias_reposo=dias_reposo,
            dias_ocupacion=dias_ocupacion, geom_wkt_4326=geom_wkt_4326,
            centroide_lat=centroide_lat, centroide_lon=centroide_lon,
        ))

    def get_potrero(self, potrero_id) -> Optional[sqlite3.Row]:
        if potrero_id is None:
            return None
        return self.query_one("SELECT * FROM potreros WHERE id = ?", (potrero_id,))


    def registrar_parto(self, vaca_tag, fecha=None, sexo_cria=None,
                        estado_cria="VIVO", peso_nacimiento=None, id_cria_tag=None,
                        notas=None, potrero_cria=None, potrero_madre=None,
                        registrado_por=None, tipo_evento="PARTO",
                        grupo_parto_id=None, padre_tag=None,
                        distocia=False) -> Optional[int]:
        """Registra un parto/evento reproductivo. Retorna el id (int) de la
        fila creada o ya existente (reintento idempotente); retorna None si
        el registro fue rechazado por autorreferencia (vaca == cría).

        ``distocia`` marca parto difícil/asistido; solo aplica a PARTO y
        GEMELAR (las pérdidas la llevan en 0 aunque se reciba en 1)."""
        tipo_evento = (tipo_evento or "PARTO").strip().upper()
        if tipo_evento not in TIPOS_EVENTO_PARTO:
            tipo_evento = "PARTO"
        distocia_flag = 1 if (distocia and tipo_evento in ("PARTO", "GEMELAR")) else 0
        # Reabsorción/momificación/maceración/muerte fetal/aborto nunca
        # generan una cría: se ignora cualquier id_cria_tag recibido por
        # error y se homologa estado_cria='MUERTO' para no romper el resto
        # del sistema (IEP, dashboard, exportador), que sigue leyendo
        # estado_cria/id_cria además del tipo_evento explícito.
        if tipo_evento in TIPOS_EVENTO_SIN_CRIA:
            id_cria_tag = None
            estado_cria = "MUERTO"

        tag_vaca_clean = str(vaca_tag).strip() if vaca_tag is not None else ""
        tag_cria_clean = str(id_cria_tag).strip() if id_cria_tag is not None else ""

        # Protección contra autorreferencias: si vaca y cría tienen el mismo tag
        if tag_cria_clean and tag_vaca_clean.upper() == tag_cria_clean.upper():
            id_cria = self.resolve_animal(tag_cria_clean, crear=True, sexo=sexo_cria, fecha_nacimiento=iso(fecha))
            if id_cria is not None:
                if sexo_cria:
                    self.execute("UPDATE animales SET sexo = COALESCE(sexo, ?) WHERE id_animal = ?", (sexo_cria, id_cria))
                if fecha:
                    self.execute("UPDATE animales SET fecha_nacimiento = COALESCE(fecha_nacimiento, ?) WHERE id_animal = ?", (iso(fecha), id_cria))
            return None

        vaca_id = self.resolve_animal(vaca_tag, crear=True, sexo="Hembra")
        # Cría que nació muerta pero con arete anotado: si el arete es nuevo,
        # se crea ya en estado MUERTO para que no entre al inventario activo.
        # Un arete que ya existe no se toca (podría ser otro animal).
        extra_cria = {"estado": "MUERTO"} if str(estado_cria or "").strip().upper() == "MUERTO" else {}
        id_cria = self.resolve_animal(id_cria_tag, crear=True, sexo=sexo_cria, fecha_nacimiento=iso(fecha), **extra_cria) if id_cria_tag else None
        # Una pajuela (código del inventario de semen, sin animal con ese tag)
        # no es un toro del hato: crearla como macho ACTIVO sin raza inflaba
        # el inventario y perdía la raza para la composición de la cría.
        padre_codigo = None
        if padre_tag and self._es_codigo_pajuela(padre_tag):
            padre_id, padre_codigo = None, str(padre_tag).strip()
        else:
            padre_id = self.resolve_animal(padre_tag, crear=True, sexo="Macho") if padre_tag else None

        # Si no se pasó padre explícito pero hay cría y vaca, sugerir y asociar automáticamente
        # según servicio previo registrado o toro en el potrero durante la concepción (~283d)
        if not padre_id and id_cria is not None and vaca_id is not None:
            try:
                sug_padre = self.sugerir_padre_parto(vaca_id, fecha)
                if sug_padre and sug_padre.get("ok") and sug_padre.get("sugerencia"):
                    t_tag = sug_padre["sugerencia"].get("toro_tag")
                    if t_tag and self._es_codigo_pajuela(t_tag):
                        padre_codigo = str(t_tag).strip()
                        if not padre_tag:
                            padre_tag = t_tag
                    elif t_tag:
                        padre_id = self.resolve_animal(t_tag, crear=True, sexo="Macho")
                        if not padre_tag:
                            padre_tag = t_tag
            except Exception:
                logger.warning("No se pudo sugerir el padre del parto de %s", vaca_tag, exc_info=True)

        if id_cria is not None and vaca_id is not None and id_cria == vaca_id:
            return None

        if id_cria is not None:
            if vaca_id is not None and id_cria != vaca_id:
                self.execute(
                    "UPDATE animales SET madre_id = COALESCE(madre_id, ?) WHERE id_animal = ? AND (madre_id IS NULL OR madre_id != ?)", (vaca_id, id_cria, id_cria)
                )
                # La cría nace en el mismo potrero donde está la madre en ese
                # momento -- si no se hereda aquí, queda "sin potrero" hasta
                # el próximo backup/import de Software Ganadero. Solo se
                # hereda si el potrero de la madre es uno real y vigente
                # (con geometría), no uno legacy de Software Ganadero --
                # heredar un potrero legacy sería peor que dejarlo sin
                # potrero: mostraría una ubicación falsa en vez de "sin dato".
                fila_vaca = self.query_one(
                    "SELECT p.id FROM animales a JOIN potreros p ON p.id = a.potrero_id "
                    "WHERE a.id_animal = ? AND p.geom_wkt_4326 IS NOT NULL", (vaca_id,)
                )
                if fila_vaca is not None:
                    self.execute(
                        "UPDATE animales SET potrero_id = COALESCE(potrero_id, ?) WHERE id_animal = ?", (fila_vaca["id"], id_cria)
                    )
            if padre_id is not None and id_cria != padre_id:
                self.execute(
                    "UPDATE animales SET padre_id = COALESCE(padre_id, ?) WHERE id_animal = ? AND (padre_id IS NULL OR padre_id != ?)", (padre_id, id_cria, id_cria)
                )
            # Herencia y cruces absorbentes automáticos de la cría
            try:
                self._aplicar_cruce_absorbente_cria(id_cria, vaca_id, padre_id or padre_codigo,
                                                    registrado_por=registrado_por)
            except Exception:
                logger.exception("Error calculando cruce absorbente para cria %s", id_cria)
            if sexo_cria:
                self.execute(
                    "UPDATE animales SET sexo = COALESCE(sexo, ?) WHERE id_animal = ?", (sexo_cria, id_cria)
                )
            if fecha:
                self.execute(
                    "UPDATE animales SET fecha_nacimiento = COALESCE(fecha_nacimiento, ?) WHERE id_animal = ?", (iso(fecha), id_cria)
                )
            # Potrero explícito de la cría (ej. la separan de la madre a otro
            # lote desde el nacimiento): pisa la herencia automática de arriba,
            # a diferencia de esa que solo aplica si la cría no tenía potrero.
            if potrero_cria:
                pid_cria = self.resolve_potrero(potrero_cria)
                if pid_cria:
                    self.execute("UPDATE animales SET potrero_id = ? WHERE id_animal = ?", (pid_cria, id_cria))
        # Potrero nuevo de la madre en el momento del parto (ej. la pasan a un
        # potrero de maternidad/postparto).
        if potrero_madre and vaca_id:
            pid_madre = self.resolve_potrero(potrero_madre)
            if pid_madre:
                self.execute("UPDATE animales SET potrero_id = ? WHERE id_animal = ?", (pid_madre, vaca_id))
        # Idempotente por clave natural: la identidad de una cría nacida es
        # (vaca, fecha, cría) -- un PARTO registrado y luego reenviado como
        # GEMELAR (o viceversa) es el mismo evento, no dos filas. Solo cuando
        # no hay cría (ABORTO/REABSORCIÓN/etc., id_cria NULL) el tipo_evento
        # sí distingue eventos distintos el mismo día. IS compara bien NULL.
        # (Ver import_partos en dbf_importer.py, que aplica la misma clave
        # antes de llamar aquí: primera capa de deduplicación.)
        if id_cria is not None:
            condiciones = {"vaca_id": vaca_id, "fecha": iso(fecha), "id_cria": id_cria}
        else:
            condiciones = {"vaca_id": vaca_id, "fecha": iso(fecha), "tipo_evento": tipo_evento, "id_cria": id_cria}
        existente = self._id_si_ya_existe("partos", condiciones)
        if existente:
            # Reintento del 2º gemelo con grupo_parto_id explícito: propaga
            # el grupo si la fila aún no tiene ninguno (NULL); nunca pisa
            # una agrupación ya existente con otro valor.
            if tipo_evento == "GEMELAR" and grupo_parto_id is not None:
                fila = self.query_one("SELECT grupo_parto_id FROM partos WHERE id = ?", (existente,))
                if fila is not None and fila["grupo_parto_id"] is None:
                    self.execute("UPDATE partos SET grupo_parto_id = ? WHERE id = ?", (grupo_parto_id, existente))
            # Reintento que ahora sí trae distocia: se propaga sin pisar
            # una marca ya existente (igual que grupo_parto_id arriba).
            if distocia_flag:
                fila_d = self.query_one("SELECT distocia FROM partos WHERE id = ?", (existente,))
                if fila_d is not None and not (fila_d["distocia"] or 0):
                    self.execute("UPDATE partos SET distocia = 1 WHERE id = ?", (existente,))
            return existente

        if padre_tag and ("toro" not in (notas or "").lower() and "padre" not in (notas or "").lower()):
            tag_p_limpio = str(padre_tag).strip()
            notas = f"Toro/Padre: {tag_p_limpio}. {notas}" if notas else f"Toro/Padre: {tag_p_limpio}"

        nuevo_id = self.insert("partos", dict(
            vaca_id=vaca_id, fecha=iso(fecha), sexo_cria=sexo_cria,
            estado_cria=estado_cria, peso_nacimiento=peso_nacimiento,
            id_cria=id_cria, notas=notas, tipo_evento=tipo_evento,
            grupo_parto_id=grupo_parto_id, distocia=distocia_flag,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))
        # Primer gemelo de un parto GEMELAR: si no se pasó grupo_parto_id
        # (aún no existe una fila hermana con la cual agrupar), el propio id
        # se usa como grupo_parto_id para que el segundo gemelo pueda
        # referenciarlo al llamar de nuevo con grupo_parto_id=nuevo_id.
        if tipo_evento == "GEMELAR" and grupo_parto_id is None:
            self.execute("UPDATE partos SET grupo_parto_id = ? WHERE id = ?", (nuevo_id, nuevo_id))
        return nuevo_id

    def sugerir_padre_parto(self, vaca_tag_or_id: Any,
                            fecha_parto: Optional[Any] = None) -> dict[str, Any]:
        """
        Calcula y sugiere el padre más probable para el parto de una vaca.
        
        Metodología zootécnica:
        1. Ventana de concepción: Fecha de parto - 283 días (promedio gestación bovina),
           con un intervalo de búsqueda de +/- 15 días (268 a 298 días).
        2. Prioridad 1: Verificar si hay un servicio registrado (IA, IATF o Monta Natural)
           en dicha ventana en la tabla `servicios`.
        3. Prioridad 2: Si no hay servicio registrado, determinar en qué potrero estaba
           la vaca en la fecha estimada de concepción (analizando traslados históricos o
           potrero actual). Luego comprobar qué toro reproductor activo oficial de la finca
           estaba en ese mismo potrero en esa fecha (Monta Natural a Campo).
        """
        # 1. Normalizar fecha de parto
        if not fecha_parto:
            d_parto = date.today()
        elif isinstance(fecha_parto, date):
            d_parto = fecha_parto
        elif isinstance(fecha_parto, str):
            try:
                d_parto = date.fromisoformat(fecha_parto.strip()[:10])
            except Exception:
                d_parto = date.today()
        else:
            d_parto = date.today()

        d_concepcion = d_parto - timedelta(days=283)
        d_min = d_concepcion - timedelta(days=15)
        d_max = d_concepcion + timedelta(days=15)
        iso_parto = d_parto.isoformat()
        iso_concepcion = d_concepcion.isoformat()
        iso_min = d_min.isoformat()
        iso_max = d_max.isoformat()

        # 2. Resolver la vaca
        if isinstance(vaca_tag_or_id, int):
            vaca = self.query_one("SELECT id_animal, tag, nombre, potrero_id FROM animales WHERE id_animal = ?", (vaca_tag_or_id,))
        else:
            tag_limpio = str(vaca_tag_or_id).strip()
            vaca = self.query_one("SELECT id_animal, tag, nombre, potrero_id FROM animales WHERE tag = ? OR UPPER(tag) = UPPER(?)", (tag_limpio, tag_limpio))

        if not vaca:
            return {
                "ok": False,
                "error": f"Vaca '{vaca_tag_or_id}' no encontrada",
                "fecha_parto": iso_parto,
                "fecha_concepcion_est": iso_concepcion,
                "sugerencia": None,
            }

        vaca_id = vaca["id_animal"]
        vaca_tag = vaca["tag"]

        # 3. Prioridad 1: Buscar servicio registrado en la ventana de concepción
        servicio = self.query_one("""
            SELECT s.id, s.fecha, s.tipo_servicio, s.toro_pajilla, s.inseminador, s.estado
            FROM servicios s
            WHERE s.vaca_id = ? 
              AND s.fecha BETWEEN ? AND ?
              AND s.toro_pajilla IS NOT NULL AND TRIM(s.toro_pajilla) != ''
            ORDER BY ABS(julianday(s.fecha) - julianday(?)) ASC
            LIMIT 1
        """, (vaca_id, iso_min, iso_max, iso_concepcion))

        if servicio and servicio["toro_pajilla"]:
            toro_tag = servicio["toro_pajilla"].strip()
            toro_info = self.query_one("SELECT id_animal, tag, nombre, raza FROM animales WHERE tag = ? OR UPPER(tag) = UPPER(?)", (toro_tag, toro_tag))
            toro_nom = toro_info["nombre"] if toro_info else ""
            toro_raza = toro_info["raza"] if toro_info else ""

            tipo_srv = (servicio["tipo_servicio"] or "IA").upper()
            dias_gest = 283
            try:
                f_srv = date.fromisoformat(servicio["fecha"][:10])
                dias_gest = (d_parto - f_srv).days
            except Exception:
                pass

            es_monta = tipo_srv in ("MONTA", "MN", "MONTA_NATURAL")
            nombre_metodo = "Monta Natural (Servicio)" if es_monta else f"Inseminación ({tipo_srv})"
            explicacion = f"Servicio registrado de {nombre_metodo} con {toro_tag}"
            if toro_nom:
                explicacion += f" ({toro_nom})"
            explicacion += f" el {servicio['fecha']} ({dias_gest} días de gestación)"

            return {
                "ok": True,
                "vaca_tag": vaca_tag,
                "fecha_parto": iso_parto,
                "fecha_concepcion_est": iso_concepcion,
                "dias_gestacion_est": dias_gest,
                "sugerencia": {
                    "toro_tag": toro_tag,
                    "toro_nombre": toro_nom,
                    "toro_raza": toro_raza,
                    "metodo": "SERVICIO_REGISTRADO",
                    "tipo_servicio": tipo_srv,
                    "fecha_servicio": servicio["fecha"],
                    "confianza": "MUY_ALTA",
                    "explicacion": explicacion,
                }
            }

        # 4. Prioridad 2: Buscar toro reproductor en el potrero compartido en la fecha de concepción
        def _obtener_potrero_en_fecha(animal_id, potrero_fallback, target_fecha):
            # Traslado previo más reciente
            tr_prev = self.query_one("""
                SELECT potrero_destino FROM traslados
                WHERE animal_id = ? AND fecha <= ? AND potrero_destino IS NOT NULL
                ORDER BY fecha DESC, id DESC LIMIT 1
            """, (animal_id, target_fecha))
            if tr_prev and tr_prev["potrero_destino"]:
                return tr_prev["potrero_destino"]
            # Primer traslado posterior (potrero_origen)
            tr_post = self.query_one("""
                SELECT potrero_origen FROM traslados
                WHERE animal_id = ? AND fecha > ? AND potrero_origen IS NOT NULL
                ORDER BY fecha ASC, id ASC LIMIT 1
            """, (animal_id, target_fecha))
            if tr_post and tr_post["potrero_origen"]:
                return tr_post["potrero_origen"]
            # Fallback a potrero maestro del animal
            return potrero_fallback

        pot_vaca_id = _obtener_potrero_en_fecha(vaca_id, vaca["potrero_id"], iso_concepcion)
        if not pot_vaca_id:
            return {
                "ok": True,
                "vaca_tag": vaca_tag,
                "fecha_parto": iso_parto,
                "fecha_concepcion_est": iso_concepcion,
                "dias_gestacion_est": 283,
                "sugerencia": None,
                "mensaje": "No se encontró registro de potrero para la vaca durante la ventana de concepción.",
            }

        pot_vaca = self.query_one("SELECT id, nombre FROM potreros WHERE id = ?", (pot_vaca_id,))
        pot_nombre = pot_vaca["nombre"] if pot_vaca else f"Potrero #{pot_vaca_id}"

        # Toros activos, y también los vendidos o muertos DESPUÉS de la
        # concepción: estaban en la finca cuando la vaca quedó preñada, así
        # que pueden ser el padre aunque ya no estén en el inventario.
        toros = self.query("""
            SELECT id_animal, tag, nombre, raza, potrero_id FROM animales a
            WHERE (estado = 'ACTIVO' AND (
                tag GLOB 'T[0-9]*'
                OR UPPER(COALESCE(notas, '')) LIKE '%REPRODUCTOR%'
                OR UPPER(COALESCE(notas, '')) LIKE '%TORO%'
            )) OR (
                estado IS NOT NULL AND estado <> 'ACTIVO'
                AND (tag GLOB 'T[0-9]*' OR UPPER(COALESCE(notas, '')) LIKE '%[REPRODUCTOR]%')
                AND MAX(
                    COALESCE((SELECT MAX(m.fecha) FROM movimientos m
                              WHERE m.animal_id = a.id_animal
                                AND UPPER(m.tipo_movimiento) = 'VENTA'), ''),
                    COALESCE((SELECT MAX(x.fecha) FROM muertes x
                              WHERE x.animal_id = a.id_animal), '')
                ) >= ?
            )
            ORDER BY CASE WHEN estado = 'ACTIVO' THEN 0 ELSE 1 END,
                     CASE WHEN tag GLOB 'T[0-9]*' THEN 0 ELSE 1 END, tag ASC
        """, (iso_concepcion,))

        coincidencias = []
        for t in toros:
            pot_t_id = _obtener_potrero_en_fecha(t["id_animal"], t["potrero_id"], iso_concepcion)
            if pot_t_id == pot_vaca_id:
                coincidencias.append(t)

        if coincidencias:
            toro_elegido = coincidencias[0]
            t_nom = toro_elegido["nombre"] or ""
            nom_display = f" ({t_nom})" if t_nom else ""
            explicacion = f"Toro {toro_elegido['tag']}{nom_display} estaba en el mismo potrero ('{pot_nombre}') durante la concepción (~283 días antes)"
            if len(coincidencias) > 1:
                otros = ", ".join([f"{c['tag']}" for c in coincidencias[1:]])
                explicacion += f" (Otros toros en el potrero: {otros})"

            return {
                "ok": True,
                "vaca_tag": vaca_tag,
                "fecha_parto": iso_parto,
                "fecha_concepcion_est": iso_concepcion,
                "dias_gestacion_est": 283,
                "sugerencia": {
                    "toro_tag": toro_elegido["tag"],
                    "toro_nombre": t_nom,
                    "toro_raza": toro_elegido["raza"] or "",
                    "metodo": "MONTA_NATURAL_POTRERO",
                    "potrero_id": pot_vaca_id,
                    "potrero_nombre": pot_nombre,
                    "confianza": "ALTA" if len(coincidencias) == 1 else "MEDIA",
                    "explicacion": explicacion,
                    "otros_toros": [c["tag"] for c in coincidencias[1:]] if len(coincidencias) > 1 else [],
                }
            }

        return {
            "ok": True,
            "vaca_tag": vaca_tag,
            "fecha_parto": iso_parto,
            "fecha_concepcion_est": iso_concepcion,
            "dias_gestacion_est": 283,
            "sugerencia": None,
            "mensaje": f"La vaca estaba en potrero '{pot_nombre}', pero no se encontró un toro reproductor en ese potrero durante la fecha de concepción ({iso_concepcion}).",
        }

    def registrar_muerte(self, animal_tag, fecha=None, causa_presunta=None,
                         notas=None, registrado_por=None) -> int:
        animal_id = self.resolve_animal(animal_tag, crear=True)
        mid = self.insert("muertes", dict(
            animal_id=animal_id, fecha=iso(fecha), causa_presunta=causa_presunta,
            notas=notas,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))
        if animal_id:
            self.execute("UPDATE animales SET estado = 'MUERTO' WHERE id_animal = ?", (animal_id,))
        return mid

    def _ahora(self) -> str:
        """Marca de tiempo de inserción (para /ultimos y /deshacer), distinta
        de ``fecha`` que es la fecha del evento de campo reportada por el
        usuario (pueden ser días distintos: se reporta hoy algo de ayer)."""
        return datetime.now().isoformat(timespec="seconds")

    def _id_si_ya_existe(self, tabla: str, condiciones: dict) -> Optional[int]:
        """Busca una fila que coincida exactamente en las columnas dadas (usa
        IS para que los None comparen correctamente contra NULL) y devuelve
        su id, o None si no existe. Usado por los registrar_* de eventos en
        vivo para que un reintento/doble envío no duplique la fila."""
        where = " AND ".join(f"{k} IS ?" for k in condiciones)
        fila = self.query_one(f"SELECT id FROM {tabla} WHERE {where}", tuple(condiciones.values()))
        return fila["id"] if fila else None

    def registrar_servicio(self, vaca_tag, fecha=None, tipo_servicio=None,
                           toro_pajilla=None, raza_toro=None, inseminador=None,
                           fep_calculada=None, estado=None, registrado_por=None) -> int:
        vaca_id = self.resolve_animal(vaca_tag, crear=True, sexo="Hembra")
        f = iso(fecha)
        # Idempotente por (vaca, fecha, tipo, toro/pajilla): dos servicios
        # reales el mismo día con distinto toro sí deben quedar ambos.
        existente = self._id_si_ya_existe("servicios", {
            "vaca_id": vaca_id, "fecha": f, "tipo_servicio": tipo_servicio, "toro_pajilla": toro_pajilla,
        })
        if existente:
            return existente
        serv_id = self.insert("servicios", dict(
            vaca_id=vaca_id, fecha=f, tipo_servicio=tipo_servicio,
            toro_pajilla=toro_pajilla, raza_toro=raza_toro, inseminador=inseminador,
            fep_calculada=iso(fep_calculada), estado=estado,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))
        if (tipo_servicio or "").upper() == "IA" and toro_pajilla:
            try:
                ok = self.descontar_pajuela(toro_pajilla, cantidad=1)
                if not ok:
                    logger.warning(
                        "No se pudo descontar pajuela automáticamente para toro/pajilla '%s' "
                        "al registrar servicio id=%s: sin stock o toro inexistente",
                        toro_pajilla, serv_id,
                    )
            except Exception as e:
                logger.warning(
                    "No se pudo descontar pajuela automáticamente para toro/pajilla '%s' "
                    "al registrar servicio id=%s: %s",
                    toro_pajilla, serv_id, e,
                )
        return serv_id

    def registrar_celo(self, vaca_tag, fecha=None, am_pm=None, notas=None, registrado_por=None) -> int:
        vaca_id = self.resolve_animal(vaca_tag, crear=True, sexo="Hembra")
        f = iso(fecha)
        existente = self._id_si_ya_existe("celos", {"vaca_id": vaca_id, "fecha": f, "am_pm": am_pm})
        if existente:
            return existente
        return self.insert("celos", dict(
            vaca_id=vaca_id, fecha=f, am_pm=am_pm, notas=notas,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))

    def registrar_tratamiento(self, animal_tag, fecha=None, producto=None,
                              principio_activo=None, dosis=None, via=None,
                              dias_retiro_leche=0, dias_retiro_carne=0,
                              fecha_fin_retiro_leche=None, fecha_fin_retiro_carne=None,
                              diagnostico=None, registrado_por=None) -> int:
        animal_id = self.resolve_animal(animal_tag, crear=True)
        f_dosis = iso(fecha) or date.today().isoformat()
        fin_leche = iso(fecha_fin_retiro_leche)
        if not fin_leche and dias_retiro_leche and int(dias_retiro_leche) > 0:
            fin_leche = iso(add_days(f_dosis, int(dias_retiro_leche)))
        fin_carne = iso(fecha_fin_retiro_carne)
        if not fin_carne and dias_retiro_carne and int(dias_retiro_carne) > 0:
            fin_carne = iso(add_days(f_dosis, int(dias_retiro_carne)))

        # Idempotente por (animal, fecha, producto, dosis, via): dos
        # tratamientos reales el mismo día con distinta dosis/vía sí quedan.
        existente = self._id_si_ya_existe("tratamientos", {
            "animal_id": animal_id, "fecha": f_dosis, "producto": producto, "dosis": dosis, "via": via,
        })
        if existente:
            return existente
        return self.insert("tratamientos", dict(
            animal_id=animal_id, fecha=f_dosis, producto=producto,
            principio_activo=principio_activo, dosis=dosis, via=via,
            dias_retiro_leche=dias_retiro_leche, dias_retiro_carne=dias_retiro_carne,
            fecha_fin_retiro_leche=fin_leche,
            fecha_fin_retiro_carne=fin_carne,
            diagnostico=diagnostico,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))

    def registrar_traslado(self, animal_tag, fecha=None, lote=None,
                           potrero_origen=None, potrero_destino=None,
                           motivo=None, registrado_por=None) -> int:
        animal_id = self.resolve_animal(animal_tag, crear=True)
        origen = self.resolve_potrero(potrero_origen) if potrero_origen else None
        destino = self.resolve_potrero(potrero_destino) if potrero_destino else None
        f = iso(fecha)
        existente = self._id_si_ya_existe("traslados", {
            "animal_id": animal_id, "fecha": f, "potrero_destino": destino,
        })
        if existente:
            return existente
        tid = self.insert("traslados", dict(
            animal_id=animal_id, lote=lote, fecha=f,
            potrero_origen=origen, potrero_destino=destino, motivo=motivo,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))
        # El traslado es el evento de "mover" un animal -- sin esto el registro
        # queda solo como nota histórica y el animal sigue apareciendo en su
        # potrero viejo en Inventario/Ficha/filtros (todos leen animales.potrero_id
        # directo, no el último traslado).
        if destino is not None:
            self.execute("UPDATE animales SET potrero_id = ? WHERE id_animal = ?", (destino, animal_id))
        return tid

    def traslados_del_lote(self, traslado_id) -> list[int]:
        """Ids de los traslados del mismo lote que ``traslado_id``: misma
        fecha, mismo origen y destino, misma persona y mismo motivo (la misma
        regla con que Últimos eventos los junta en un renglón)."""
        fila = self.query_one("SELECT * FROM traslados WHERE id = ?", (traslado_id,))
        if not fila:
            return []
        filas = self.query(
            "SELECT id FROM traslados WHERE fecha IS ? AND potrero_origen IS ? AND potrero_destino IS ?"
            " AND COALESCE(CAST(registrado_por AS TEXT), '') = COALESCE(CAST(? AS TEXT), '')"
            " AND COALESCE(motivo, '') = COALESCE(?, '') ORDER BY id DESC",
            (fila["fecha"], fila["potrero_origen"], fila["potrero_destino"],
             fila["registrado_por"], fila["motivo"]),
        )
        return [int(f["id"]) for f in filas]

    def trasladar_vaca_con_cria(self, vaca_tag, fecha=None, lote=None,
                                potrero_origen=None, potrero_destino=None,
                                motivo=None, cria_tag=None,
                                registrado_por=None) -> Optional[str]:
        """Traslado de la vaca junto con su cría al pie (casilla "¿Mover
        también la cría?" de Registrar > Traslado). Cada una queda con su
        propio traslado; el origen de la cría es el potrero donde estaba ella.
        Devuelve el arete de la cría movida, o None si la vaca no tenía cría
        al pie (solo se mueve la vaca)."""
        cria = self.cria_al_pie_para_venta(vaca_tag, cria_tag)
        self.registrar_traslado(vaca_tag, fecha=fecha, lote=lote,
                                potrero_origen=potrero_origen,
                                potrero_destino=potrero_destino,
                                motivo=motivo, registrado_por=registrado_por)
        if not cria:
            return None
        fila = self.get_animal(self.resolve_animal(cria))
        origen_cria = fila["potrero_id"] if fila and fila["potrero_id"] else potrero_origen
        nota = f"Con su madre {str(vaca_tag).strip()}"
        self.registrar_traslado(cria, fecha=fecha, lote=lote,
                                potrero_origen=origen_cria,
                                potrero_destino=potrero_destino,
                                motivo=f"{motivo} · {nota}" if motivo else nota,
                                registrado_por=registrado_por)
        return cria

    def registrar_destete(self, cria_tag, fecha=None, peso_kg=None,
                          potrero_cria=None, potrero_madre=None, cond_corporal_madre=None,
                          peso_madre_kg=None, notas=None, registrado_por=None) -> int:
        """Registra el destete de una cría (se separa de la madre, suele pasar
        a potrero de levante) y opcionalmente el estado de la madre en ese
        mismo momento (peso, condición corporal, nuevo potrero -- muchas
        veces coincide con el secado de la vaca antes del próximo parto).
        Equivalente a la pantalla "Secados/Destetos" de Software Ganadero."""
        cria_id = self.resolve_animal(cria_tag, crear=True)
        f = iso(fecha)
        existente = self._id_si_ya_existe("destetes", {"animal_id": cria_id, "fecha": f})
        if existente:
            return existente

        fila_cria = self.get_animal(cria_id)
        madre_id = fila_cria["madre_id"] if fila_cria else None

        pot_cria_id = self.resolve_potrero(potrero_cria) if potrero_cria else None
        pot_madre_id = self.resolve_potrero(potrero_madre) if potrero_madre else None

        did = self.insert("destetes", dict(
            animal_id=cria_id, madre_id=madre_id, fecha=f, peso_kg=peso_kg,
            potrero_cria=pot_cria_id, potrero_madre=pot_madre_id,
            peso_madre_kg=peso_madre_kg, cond_corporal_madre=cond_corporal_madre,
            notas=notas, creado_en=self._ahora(), registrado_por=registrado_por,
        ))

        if peso_kg is not None:
            self.registrar_pesaje(cria_tag, fecha=f, peso_kg=peso_kg, evento="DESTETE", registrado_por=registrado_por)
        if potrero_cria:
            self.registrar_traslado(cria_tag, fecha=f, potrero_destino=potrero_cria,
                                    motivo="Destete", registrado_por=registrado_por)
        if potrero_madre and madre_id:
            madre_fila = self.get_animal(madre_id)
            if madre_fila:
                self.registrar_traslado(madre_fila["tag"], fecha=f, potrero_destino=potrero_madre,
                                        motivo="Destete de cría", registrado_por=registrado_por)
        return did

    def registrar_secado(self, vaca_tag, fecha=None, potrero_destino=None,
                         cond_corporal=None, motivo=None, notas=None,
                         registrado_por=None) -> int:
        """Registra el secado REAL de una vaca lechera (deja de ordeñarse),
        como evento independiente del destete de su cría -- una vaca puede
        destetar y seguir en ordeño con normalidad; el secado es una
        decisión posterior y separada que antes solo se estimaba por días
        desde el último parto (ver `dashboard_data.datos_ficha`, que
        prioriza este registro cuando existe)."""
        vaca_id = self.resolve_animal(vaca_tag, crear=True, sexo="Hembra")
        f = iso(fecha)
        existente = self._id_si_ya_existe("secados", {"animal_id": vaca_id, "fecha": f})
        if existente:
            return existente

        pot_id = self.resolve_potrero(potrero_destino) if potrero_destino else None

        sid = self.insert("secados", dict(
            animal_id=vaca_id, fecha=f, potrero_destino=pot_id,
            cond_corporal=cond_corporal, motivo=motivo, notas=notas,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))

        if potrero_destino:
            self.registrar_traslado(vaca_tag, fecha=f, potrero_destino=potrero_destino,
                                    motivo="Secado", registrado_por=registrado_por)
        if cond_corporal is not None:
            self.registrar_condicion_corporal(vaca_tag, fecha=f, valor=cond_corporal,
                                              notas="Al secado", registrado_por=registrado_por)
        return sid

    TIPOS_MANEJO = ("TOPIZADO", "CASTRACION", "ENTERO", "MARCACION",
                    "VACUNA_AFTOSA", "VACUNA_BRUCELOSIS", "VACUNA_OTRA",
                    "TORO_SERVICIO", "TORO_DESCANSO")

    def registrar_manejo(self, animal_tag, tipo, fecha=None, producto=None,
                         lote_producto=None, notas=None, registrado_por=None,
                         responsable=None) -> Optional[int]:
        """Registra un manejo de campo (topizado, castración, marcación o
        vacuna de ciclo). Idempotente por animal + tipo + fecha. En una
        MARCACION con ``notas`` (el hierro) completa ``animales.hierro`` si
        estaba vacío."""
        tipo_n = str(tipo or "").strip().upper()
        if tipo_n not in self.TIPOS_MANEJO:
            raise ValueError(f"tipo de manejo no válido: {tipo}")
        animal_id = self.resolve_animal(animal_tag)
        if animal_id is None:
            return None
        f = iso(fecha) or date.today().isoformat()
        # Los cambios servicio/descanso de un toro pueden alternar el mismo día.
        if not tipo_n.startswith("TORO_"):
            existente = self._id_si_ya_existe("manejos", {"animal_id": animal_id, "tipo": tipo_n, "fecha": f})
            if existente:
                return existente
        mid = self.insert("manejos", dict(
            animal_id=animal_id, fecha=f, tipo=tipo_n, producto=producto,
            lote_producto=lote_producto, notas=notas, responsable=responsable,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))
        if tipo_n == "MARCACION" and notas:
            self.execute(
                "UPDATE animales SET hierro = ? WHERE id_animal = ? AND (hierro IS NULL OR TRIM(hierro) = '')",
                (str(notas).strip(), animal_id),
            )
        return mid

    def registrar_pausa_ordeno(self, vaca_tag, fecha_inicio=None, motivo=None,
                               notas=None, registrado_por=None) -> Optional[int]:
        """Marca que una vaca en ordeño dejó de ordeñarse TEMPORALMENTE (ej.
        se soltó el ternero con la vaca porque nació flaco), sin secarla --
        distinto de un secado real (ver `registrar_secado`). Si ya tiene una
        pausa abierta, no crea una segunda."""
        vaca_id = self.resolve_animal(vaca_tag)
        if vaca_id is None:
            return None
        abierta = self.pausa_ordeno_abierta(vaca_id)
        if abierta:
            return abierta["id"]
        f = iso(fecha_inicio) or date.today().isoformat()
        return self.insert("pausas_ordeno", dict(
            animal_id=vaca_id, fecha_inicio=f, motivo=motivo, notas=notas,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))

    def reanudar_ordeno(self, vaca_tag, fecha_fin=None, registrado_por=None) -> bool:
        """Cierra la pausa de ordeño abierta de una vaca -- vuelve a
        contarse como vaca que se está ordeñando de verdad."""
        vaca_id = self.resolve_animal(vaca_tag)
        if vaca_id is None:
            return False
        f = iso(fecha_fin) or date.today().isoformat()
        cur = self.execute(
            "UPDATE pausas_ordeno SET fecha_fin = ? WHERE animal_id = ? AND fecha_fin IS NULL",
            (f, vaca_id),
        )
        return cur.rowcount > 0

    def pausa_ordeno_abierta(self, vaca_tag_or_id) -> Optional[sqlite3.Row]:
        """Pausa de ordeño actualmente abierta de una vaca, o None."""
        vaca_id = self.resolve_animal(vaca_tag_or_id)
        if vaca_id is None:
            return None
        return self.query_one(
            "SELECT id, fecha_inicio, motivo, notas FROM pausas_ordeno "
            "WHERE animal_id = ? AND fecha_fin IS NULL "
            "ORDER BY fecha_inicio DESC, id DESC LIMIT 1",
            (vaca_id,),
        )

    def resumen_ordeno(self) -> dict:
        """Cuenta, sobre el hato ACTIVO, cuántas vacas están en ordeño vs
        cuántas de esas se están ordeñando de verdad (restando las pausas
        abiertas). Mismo criterio que la ficha y la lista "Secar"
        (engine/lactancia.py). El último número es el que debe dividir los
        litros vendidos para sacar el promedio de litros/vaca/día."""
        try:
            from ..engine.lactancia import estados_lactancia
        except ImportError:  # ejecución directa
            from src.engine.lactancia import estados_lactancia  # type: ignore
        estados = [e["estado"] for e in estados_lactancia(self).values()]
        en_pausa = estados.count("PAUSADA")
        en_ordeno = estados.count("EN_ORDENO") + en_pausa
        return {"en_ordeno": en_ordeno, "en_pausa": en_pausa, "ordenandose": en_ordeno - en_pausa}

    def cria_activa_de_madre(self, madre_tag) -> Optional[dict]:
        """Busca la cría ACTIVA más reciente de una vaca que aún no fue
        destetada (sin fila en `destetes`). La usa Captura > Destete para
        que el operario busque por el arete de la VACA -- que suele
        recordar de memoria mejor que el de una cría reciente -- y el
        sistema resuelva la cría automáticamente en vez de forzarlo a
        buscar/escribir el arete de la cría primero."""
        madre_id = self.resolve_animal(madre_tag)
        if madre_id is None:
            return None
        fila = self.query_one(
            "SELECT a.tag, a.fecha_nacimiento FROM animales a "
            "WHERE a.madre_id = ? AND a.estado = 'ACTIVO' "
            "AND a.id_animal NOT IN (SELECT animal_id FROM destetes) "
            "ORDER BY a.fecha_nacimiento DESC, a.id_animal DESC LIMIT 1",
            (madre_id,),
        )
        return dict(fila) if fila else None

    def vaca_ya_secada(self, vaca_tag) -> bool:
        """True si la vaca ya tiene un secado registrado desde su último
        parto (o cualquier secado si no tiene partos). Evita duplicar el
        secado cuando se marca "Secar también la madre" en un destete."""
        vaca_id = self.resolve_animal(vaca_tag)
        if vaca_id is None:
            return False
        parto = self.ultimo_parto(vaca_id)
        desde = parto["fecha"] if parto and parto["fecha"] else "0001-01-01"
        fila = self.query_one(
            "SELECT 1 AS ok FROM secados WHERE animal_id = ? AND fecha >= ? LIMIT 1",
            (vaca_id, desde),
        )
        return fila is not None

    def destetar_cria_al_secar(self, vaca_tag, fecha=None, cria_tag=None,
                               potrero_cria=None, registrado_por=None) -> Optional[str]:
        """Casilla "Destetar también la cría" del Secado: registra el destete
        (evento aparte) de la cría activa sin destetar de la vaca. Devuelve
        el arete de la cría destetada, o None si no había ninguna. No
        duplica: una cría ya destetada no se vuelve a destetar."""
        tag = str(cria_tag or "").strip()
        if tag:
            cria_id = self.resolve_animal(tag)
            fila = self.get_animal(cria_id) if cria_id is not None else None
            madre_id = self.resolve_animal(vaca_tag)
            ya = cria_id is not None and self.query_one(
                "SELECT 1 AS ok FROM destetes WHERE animal_id = ? LIMIT 1", (cria_id,))
            # Solo la cría que el operario vio en pantalla, si sigue siendo
            # de esta vaca, activa y sin destetar; si no, se busca de nuevo.
            if not fila or ya or fila["madre_id"] != madre_id or fila["estado"] != "ACTIVO":
                tag = ""
        if not tag:
            cria = self.cria_activa_de_madre(vaca_tag)
            tag = cria["tag"] if cria else ""
        if not tag:
            return None
        # Si se eligió potrero para la cría, registrar_destete guarda el
        # traslado (motivo "Destete") igual que el formulario de Destete.
        self.registrar_destete(tag, fecha=fecha, potrero_cria=potrero_cria or None,
                               notas="Destetada junto con el secado de la madre",
                               registrado_por=registrado_por)
        return tag

    def secar_madre_al_destetar(self, cria_tag, fecha=None, vaca_tag=None,
                                potrero_destino=None, cond_corporal=None,
                                registrado_por=None) -> Optional[str]:
        """Casilla "Secar también la madre" del Destete: registra el secado
        (evento aparte) de la madre. Devuelve el arete de la vaca secada, o
        None si no se encontró la madre o ya estaba secada desde su último
        parto."""
        madre_tag = None
        cria_id = self.resolve_animal(cria_tag) if cria_tag else None
        fila_cria = self.get_animal(cria_id) if cria_id is not None else None
        if fila_cria and fila_cria["madre_id"]:
            madre = self.get_animal(fila_cria["madre_id"])
            madre_tag = madre["tag"] if madre else None
        if not madre_tag and vaca_tag:
            vid = self.resolve_animal(vaca_tag)
            madre_tag = str(vaca_tag).strip() if vid is not None else None
        if not madre_tag or self.vaca_ya_secada(madre_tag):
            return None
        self.registrar_secado(madre_tag, fecha=fecha, potrero_destino=potrero_destino,
                              cond_corporal=cond_corporal, motivo="Destete de la cría",
                              notas="Secada junto con el destete de la cría",
                              registrado_por=registrado_por)
        return madre_tag

    def animales_activos_en_potrero(self, potrero_id: int) -> list[str]:
        """Tags de los animales ACTIVOS cuyo potrero vigente es `potrero_id`
        (último traslado por fecha/id, o potrero_id si no tiene traslados)."""
        filas = self.query(
            "SELECT a.tag FROM animales a "
            f"WHERE a.estado = 'ACTIVO' AND a.tag IS NOT NULL AND {POTRERO_VIGENTE_SUBQUERY} = ?",
            (potrero_id,),
        )
        return [f["tag"] for f in filas]

    def potreros_reales(self) -> list[sqlite3.Row]:
        """Filas de potreros físicos/actuales (geom WGS84, excluye legacy DBF)."""
        return self.query(
            f"SELECT * FROM potreros WHERE {SQL_POTRERO_REAL} ORDER BY nombre"
        )

    def potrero_vigente_de_animal(self, animal_id: int) -> Optional[int]:
        """Potrero vigente de un animal (último traslado o potrero_id)."""
        fila = self.query_one(
            f"SELECT {POTRERO_VIGENTE_SUBQUERY} AS pot FROM animales a WHERE a.id_animal = ?",
            (animal_id,),
        )
        return fila["pot"] if fila else None

    def registrar_pesaje(self, animal_tag, fecha=None, peso_kg=None,
                         gmd_calculada=None, evento=None, registrado_por=None) -> int:
        animal_id = self.resolve_animal(animal_tag, crear=True)
        f = iso(fecha)
        # Mismo animal + misma fecha + mismo peso exacto: en la práctica
        # siempre es la misma nota reenviada, no dos pesajes reales idénticos.
        existente = self._id_si_ya_existe("pesajes", {
            "animal_id": animal_id, "fecha": f, "peso_kg": peso_kg,
        })
        if existente:
            return existente
        return self.insert("pesajes", dict(
            animal_id=animal_id, fecha=f, peso_kg=peso_kg,
            gmd_calculada=gmd_calculada, evento=evento,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))

    def registrar_produccion_leche(self, fecha=None, litros=0.0, animal_tag=None,
                                   notas=None, registrado_por=None) -> int:
        f = iso(fecha) or date.today().isoformat()
        aid = self.resolve_animal(animal_tag) if animal_tag else None
        return self.insert("produccion_leche", dict(
            animal_id=aid, fecha=f, litros=float(litros or 0.0), notas=notas,
        ))

    def registrar_control_leche(self, animal_tag, fecha=None, litros_am=None, litros_pm=None,
                                registrado_por=None) -> Optional[int]:
        """Control lechero de una vaca (ordeño de la mañana + la tarde).

        Idempotente por vaca y fecha: repetir el control del día reemplaza el
        anterior (corregir un dato no duplica la fila). No toca las filas
        del tanque (animal_id NULL). Devuelve None si no hay litros."""
        def _num(v):
            try:
                return max(0.0, float(str(v).replace(",", "."))) if v not in (None, "") else None
            except (TypeError, ValueError):
                return None
        am, pm = _num(litros_am), _num(litros_pm)
        if am is None and pm is None:
            return None
        aid = self.resolve_animal(animal_tag)
        if aid is None:
            raise ValueError(f"No existe el animal {animal_tag}")
        f = iso(fecha) or date.today().isoformat()
        total = round((am or 0.0) + (pm or 0.0), 2)
        partes = [f"AM {am:g}" if am is not None else "", f"PM {pm:g}" if pm is not None else ""]
        notas = "Control lechero " + " · ".join(x for x in partes if x)
        self.execute("DELETE FROM produccion_leche WHERE animal_id = ? AND fecha = ? AND notas LIKE 'Control lechero%'",
                     (aid, f))
        return self.insert("produccion_leche", dict(animal_id=aid, fecha=f, litros=total, notas=notas))

    def registrar_movimiento(self, animal_tag, fecha=None, tipo_movimiento=None,
                             procedencia_destino=None, precio=None, notas=None,
                             registrado_por=None) -> int:
        animal_id = self.resolve_animal(animal_tag, crear=True)
        f = iso(fecha)
        # Idempotente por (animal_id, fecha, tipo_movimiento): un animal no se
        # vende/compra dos veces el mismo día, así que una nota repetida
        # (doble envío, reintento de red) no debe duplicar el movimiento.
        existente = self._id_si_ya_existe("movimientos", {
            "animal_id": animal_id, "fecha": f, "tipo_movimiento": tipo_movimiento,
        })
        if existente:
            return existente
        mid = self.insert("movimientos", dict(
            animal_id=animal_id, fecha=f, tipo_movimiento=tipo_movimiento,
            procedencia_destino=procedencia_destino, precio=precio, notas=notas,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))
        if animal_id:
            tipo_u = str(tipo_movimiento or "").strip().upper()
            if tipo_u == "VENTA":
                self.execute("UPDATE animales SET estado = 'VENDIDO' WHERE id_animal = ?", (animal_id,))
            elif tipo_u == "DESCARTE":
                self.execute("UPDATE animales SET estado = 'DESCARTE' WHERE id_animal = ?", (animal_id,))
        return mid

    def registrar_venta(self, animal_tag, fecha=None, comprador=None, precio=None,
                        peso_kg=None, motivo=None, notas=None, registrado_por=None) -> int:
        """Registra la venta de un semoviente: crea el movimiento de VENTA, actualiza
        el estado del animal a 'VENDIDO' (sale del inventario activo) y, si se especifica
        peso_kg, registra el pesaje de salida correspondiente.

        Solo se vende un animal que ya existe y está ACTIVO: un arete mal escrito
        no crea un animal nuevo "vendido" y un animal muerto o ya vendido no se
        vuelve a vender (ValueError con el motivo). La misma venta reenviada
        (mismo animal y fecha) devuelve el movimiento existente."""
        tag = str(animal_tag or "").strip()
        if not tag:
            raise ValueError("Falta el arete del animal vendido")
        animal = self.get_animal(tag)
        if animal is None:
            raise ValueError(f"No existe el animal {tag}; revise el arete")
        existente = self._id_si_ya_existe("movimientos", {
            "animal_id": animal["id_animal"], "fecha": iso(fecha), "tipo_movimiento": "VENTA",
        })
        if existente:
            return existente
        if animal["estado"] != "ACTIVO":
            raise ValueError(f"El animal {tag} no está activo (estado {animal['estado'] or 'sin estado'})")

        p_num = None
        if peso_kg not in (None, ""):
            try:
                p_num = float(peso_kg)
            except (TypeError, ValueError):
                p_num = None
            if p_num is None or p_num <= 0:
                logger.warning("Venta de %s: peso de salida inválido %r, no se registra", tag, peso_kg)
                p_num = None

        notas_partes = []
        if p_num:
            notas_partes.append(f"Peso: {p_num:g} kg")
        if motivo:
            notas_partes.append(str(motivo).strip())
        if notas:
            notas_partes.append(str(notas).strip())
        notas_full = " · ".join(notas_partes) if notas_partes else None

        mid = self.registrar_movimiento(
            animal_tag=tag, fecha=fecha, tipo_movimiento="VENTA",
            procedencia_destino=comprador, precio=precio, notas=notas_full,
            registrado_por=registrado_por,
        )
        if p_num:
            self.registrar_pesaje(
                animal_tag=tag, fecha=fecha, peso_kg=p_num,
                evento="PESAJE_VENTA", registrado_por=registrado_por,
            )
        return mid

    def cria_al_pie_de_madre(self, madre_tag) -> Optional[dict]:
        """La cría activa sin destetar de la vaca, solo si de verdad sigue al
        pie: la madre no se ha secado después de que nació (una vaca seca ya
        no está criando; Jaime, 2026-11-28, vaca A035). No hay límite de edad:
        la cría se desteta cuando la vaca lleva unos 7 meses de preñez, así
        que si la vaca no se preña puede tener más de un año al pie. La usa
        la Venta para ofrecer "Vender también la cría"."""
        cria = self.cria_activa_de_madre(madre_tag)
        if not cria:
            return None
        try:
            nac = date.fromisoformat(str(cria.get("fecha_nacimiento") or "")[:10])
        except ValueError:
            nac = None
        madre_id = self.resolve_animal(madre_tag)
        seca = self.query_one(
            "SELECT 1 AS ok FROM secados WHERE animal_id = ? AND fecha >= ? LIMIT 1",
            (madre_id, nac.isoformat() if nac else "0001-01-01"),
        )
        return None if seca else cria

    def cria_al_pie_para_venta(self, vaca_tag, cria_tag=None) -> Optional[str]:
        """Arete de la cría que se vende o se mueve junto con la vaca
        (casillas "Vender también la cría" y "¿Mover también la cría?"). Acepta la cría que el operario vio en
        pantalla solo si sigue siendo de esta vaca y está ACTIVA; si no, busca
        la cría activa sin destetar más reciente. None si no hay ninguna."""
        madre_id = self.resolve_animal(vaca_tag)
        if madre_id is None:
            return None
        tag = str(cria_tag or "").strip()
        if tag:
            cid = self.resolve_animal(tag)
            fila = self.get_animal(cid) if cid is not None else None
            if fila and fila["madre_id"] == madre_id and fila["estado"] == "ACTIVO":
                return fila["tag"]
        cria = self.cria_al_pie_de_madre(vaca_tag)
        return cria["tag"] if cria else None

    def vender_vaca_con_cria(self, vaca_tag, fecha=None, comprador=None, precio=None,
                             precio_cria=None, peso_kg=None, motivo=None, notas=None,
                             cria_tag=None, registrado_por=None) -> Optional[str]:
        """Venta de la vaca junto con su cría al pie: cada una queda como su
        propia venta (las dos pasan a VENDIDO). ``precio`` es el total de las
        dos; si se indica ``precio_cria`` (menor que el total) se reparte, si
        no el total queda en la venta de la vaca. Devuelve el arete de la cría
        vendida, o None si la vaca no tenía cría (solo se vende la vaca)."""
        cria = self.cria_al_pie_para_venta(vaca_tag, cria_tag)
        try:
            total = float(precio) if precio not in (None, "") else None
        except (TypeError, ValueError):
            total = None
        try:
            p_cria = float(precio_cria) if precio_cria not in (None, "") else None
        except (TypeError, ValueError):
            p_cria = None
        if p_cria is not None and (p_cria <= 0 or (total is not None and p_cria >= total)):
            p_cria = None
        precio_vaca = total
        if cria and p_cria is not None and total is not None:
            precio_vaca = total - p_cria
        nota_vaca = notas
        if cria:
            extra = f"Vendida con su cría {cria}"
            if p_cria is None and total is not None:
                extra += " (precio de las dos)"
            nota_vaca = f"{extra} · {notas}" if notas else extra
        self.registrar_venta(vaca_tag, fecha=fecha, comprador=comprador, precio=precio_vaca,
                             peso_kg=peso_kg, motivo=motivo, notas=nota_vaca,
                             registrado_por=registrado_por)
        if not cria:
            return None
        nota_cria = f"Vendida junto con su madre {str(vaca_tag).strip()}"
        if p_cria is None and total is not None:
            nota_cria += " (precio incluido en la venta de la madre)"
        self.registrar_venta(cria, fecha=fecha, comprador=comprador, precio=p_cria,
                             motivo="Cría al pie", notas=nota_cria,
                             registrado_por=registrado_por)
        return cria

    def registrar_compra(self, animal_tag, fecha=None, vendedor=None, precio=None,
                         sexo=None, raza=None, fecha_nacimiento=None, color=None,
                         potrero=None, peso_kg=None, notas=None, registrado_por=None) -> int:
        """Compra de un animal (Registrar → Compra de animal): crea el animal
        ACTIVO y guarda el movimiento COMPRA con su precio en un solo paso.
        El precio sale en Finanzas como egreso "Compra de animales" y en el
        costo del animal (ver resumen_finanzas y costeo_real), por eso no se
        anota aparte en ``finanzas``. Con ``peso_kg`` queda su pesaje de
        llegada.

        El arete debe ser nuevo: si ya existe un animal con ese arete (activo,
        vendido o muerto) se rechaza con ValueError, para no pisar la historia
        de otro animal. La misma compra reenviada (mismo arete y fecha, por la
        cola sin señal) devuelve el movimiento que ya existe."""
        tag = str(animal_tag or "").strip()
        if not tag:
            raise ValueError("Falta el arete del animal comprado")
        f = iso(fecha) or date.today().isoformat()
        animal = self.get_animal(tag)
        if animal is not None:
            existente = self._id_si_ya_existe("movimientos", {
                "animal_id": animal["id_animal"], "fecha": f, "tipo_movimiento": "COMPRA",
            })
            if existente:
                return existente
            estado = str(animal["estado"] or "sin estado").lower()
            raise ValueError(f"Ya hay un animal con el arete {animal['tag']} ({estado}); "
                             "use otro arete para el animal comprado")

        p_num = None
        if peso_kg not in (None, ""):
            try:
                p_num = float(peso_kg)
            except (TypeError, ValueError):
                p_num = None
            if p_num is not None and p_num <= 0:
                p_num = None
        try:
            precio_num = float(precio) if precio not in (None, "") else None
        except (TypeError, ValueError):
            precio_num = None
        if precio_num is not None and precio_num < 0:
            precio_num = None

        vend = str(vendedor or "").strip() or None
        nota_animal = f"Comprado el {f}" + (f" a {vend}" if vend else "")
        if notas:
            nota_animal += f" · {str(notas).strip()}"
        sexo_txt = str(sexo or "").strip()
        sexo_norm = ("Hembra" if sexo_txt.upper().startswith(("H", "F"))
                     else "Macho" if sexo_txt.upper().startswith("M") else (sexo_txt or None))
        self.registrar_animal(
            tag, sexo=sexo_norm, raza=(str(raza).strip() or None) if raza else None,
            fecha_nacimiento=fecha_nacimiento or None, color=(str(color).strip() or None) if color else None,
            potrero=(str(potrero).strip() or None) if potrero else None,
            estado="ACTIVO", notas=nota_animal,
        )
        notas_mov = []
        if p_num:
            notas_mov.append(f"Peso: {p_num:g} kg")
        if notas:
            notas_mov.append(str(notas).strip())
        mid = self.registrar_movimiento(
            animal_tag=tag, fecha=f, tipo_movimiento="COMPRA",
            procedencia_destino=vend, precio=precio_num,
            notas=" · ".join(notas_mov) or None, registrado_por=registrado_por,
        )
        if p_num:
            self.registrar_pesaje(animal_tag=tag, fecha=f, peso_kg=p_num,
                                  evento="PESAJE_COMPRA", registrado_por=registrado_por)
        return mid

    def _animal_solo_de_compra(self, animal_id: int) -> bool:
        """True si el animal no tiene nada más que su compra (y el pesaje de
        llegada): al deshacer esa compra se puede borrar el animal sin perder
        historia. Cualquier otro registro, o crías suyas, lo conservan."""
        if self.query_one("SELECT 1 AS ok FROM animales WHERE madre_id = ? OR padre_id = ? LIMIT 1",
                          (animal_id, animal_id)):
            return False
        consultas = [
            ("partos", "vaca_id = ? OR id_cria = ?", 2), ("servicios", "vaca_id = ?", 1),
            ("celos", "vaca_id = ?", 1), ("diagnosticos_gestacion", "vaca_id = ?", 1),
            ("muertes", "animal_id = ?", 1), ("tratamientos", "animal_id = ?", 1),
            ("traslados", "animal_id = ?", 1), ("destetes", "animal_id = ?", 1),
            ("secados", "animal_id = ?", 1), ("movimientos", "animal_id = ?", 1),
            ("condicion_corporal", "animal_id = ?", 1), ("produccion_leche", "animal_id = ?", 1),
            ("pesajes", "animal_id = ? AND COALESCE(evento, '') <> 'PESAJE_COMPRA'", 1),
            ("finanzas", "animal_id = ?", 1),
            ("lote_iatf_animales", "animal_id = ?", 1), ("pausas_ordeno", "animal_id = ?", 1),
        ]
        for tabla, cond, n in consultas:
            try:
                if self.query_one(f"SELECT 1 AS ok FROM {tabla} WHERE {cond} LIMIT 1", (animal_id,) * n):
                    return False
            except sqlite3.OperationalError:
                continue
        return True

    def registrar_finanza(self, fecha=None, tipo=None, categoria=None, concepto=None,
                          monto=0.0, litros=None, animal_tag=None, potrero=None,
                          contraparte=None, foto_ruta=None, notas=None,
                          registrado_por=None) -> int:
        f = iso(fecha) or date.today().isoformat()
        animal_id = self.resolve_animal(animal_tag) if animal_tag else None
        potrero_id = self.resolve_potrero(potrero) if potrero else None
        return self.insert("finanzas", dict(
            fecha=f, tipo=(tipo or "").strip().upper(), categoria=(categoria or "").strip().upper(),
            concepto=concepto, monto=float(monto or 0.0), litros=(float(litros) if litros is not None else None),
            animal_id=animal_id, potrero_id=potrero_id, contraparte=contraparte,
            foto_ruta=foto_ruta, notas=notas,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))

    def editar_finanza(self, id_finanza: int, fecha=None, tipo=None, categoria=None,
                       concepto=None, monto=None, litros=None, animal_tag=None,
                       potrero=None, contraparte=None, notas=None) -> bool:
        """Edita un movimiento de `finanzas` ya existente. Cada argumento en
        None se deja tal cual estaba (no se toca); para vaciar un campo de
        texto opcional (concepto/contraparte/notas) pase "" explícitamente.
        Devuelve False si el id no existe."""
        existente = self.query_one("SELECT id FROM finanzas WHERE id = ?", (id_finanza,))
        if not existente:
            return False
        campos: dict[str, Any] = {}
        if fecha is not None:
            campos["fecha"] = iso(fecha) or fecha
        if tipo is not None:
            campos["tipo"] = str(tipo).strip().upper()
        if categoria is not None:
            campos["categoria"] = str(categoria).strip().upper()
        if concepto is not None:
            campos["concepto"] = concepto
        if monto is not None:
            campos["monto"] = float(monto)
        if litros is not None:
            campos["litros"] = float(litros) if litros != "" else None
        if animal_tag is not None:
            campos["animal_id"] = self.resolve_animal(animal_tag) if animal_tag else None
        if potrero is not None:
            campos["potrero_id"] = self.resolve_potrero(potrero) if potrero else None
        if contraparte is not None:
            campos["contraparte"] = contraparte
        if notas is not None:
            campos["notas"] = notas
        if not campos:
            return True
        sets = ", ".join(f"{k} = ?" for k in campos)
        self.execute(f"UPDATE finanzas SET {sets} WHERE id = ?", tuple(campos.values()) + (id_finanza,))
        return True

    def eliminar_finanza(self, id_finanza: int) -> bool:
        """Borra un movimiento de `finanzas` (ingreso/gasto manual). No toca
        `movimientos` (ventas/compras de animales), que se gestionan aparte."""
        existente = self.query_one("SELECT id FROM finanzas WHERE id = ?", (id_finanza,))
        if not existente:
            return False
        self.execute("DELETE FROM finanzas WHERE id = ?", (id_finanza,))
        return True

    def resumen_finanzas(self, desde: str, hasta: str) -> dict:
        """Resumen de Ingresos/Egresos/Utilidad entre `desde` y `hasta` (ISO),
        combinando el libro de `finanzas` con las ventas/compras de animales
        de `movimientos` (que ya traen su propio `precio`, sin duplicar)."""
        filas_finanzas = self.query(
            "SELECT tipo, categoria, SUM(monto) AS total, COUNT(*) AS n "
            "FROM finanzas WHERE fecha >= ? AND fecha <= ? GROUP BY tipo, categoria",
            (desde, hasta),
        )
        filas_animales = self.query(
            "SELECT UPPER(tipo_movimiento) AS tipo_movimiento, SUM(COALESCE(precio, 0)) AS total, COUNT(*) AS n "
            "FROM movimientos WHERE fecha >= ? AND fecha <= ? AND precio IS NOT NULL AND precio > 0 "
            "GROUP BY UPPER(tipo_movimiento)",
            (desde, hasta),
        )

        categorias: list[dict] = []
        total_ingresos = 0.0
        total_egresos = 0.0
        for fila in filas_finanzas:
            tipo = (fila["tipo"] or "").upper()
            total = float(fila["total"] or 0.0)
            categorias.append({"tipo": tipo, "categoria": fila["categoria"], "total": total, "n": fila["n"]})
            if tipo == "INGRESO":
                total_ingresos += total
            elif tipo == "EGRESO":
                total_egresos += total

        for fila in filas_animales:
            tm = fila["tipo_movimiento"] or ""
            total = float(fila["total"] or 0.0)
            if tm == "VENTA":
                categorias.append({"tipo": "INGRESO", "categoria": "VENTA_ANIMAL", "total": total, "n": fila["n"]})
                total_ingresos += total
            elif tm == "COMPRA":
                categorias.append({"tipo": "EGRESO", "categoria": "COMPRA_ANIMAL", "total": total, "n": fila["n"]})
                total_egresos += total

        return {
            "desde": desde, "hasta": hasta,
            "total_ingresos": round(total_ingresos, 2),
            "total_egresos": round(total_egresos, 2),
            "utilidad": round(total_ingresos - total_egresos, 2),
            "categorias": categorias,
        }

    def flujo_caja_mensual(self, desde: str, hasta: str) -> list[dict]:
        """Ingresos/egresos/utilidad por mes calendario entre desde y hasta
        (misma fuente que ``resumen_finanzas`` -- finanzas + ventas/compras
        de animales -- pero agrupado por mes para ver estacionalidad, no
        solo el acumulado del periodo)."""
        filas_finanzas = self.query(
            "SELECT strftime('%Y-%m', fecha) AS mes, tipo, SUM(monto) AS total "
            "FROM finanzas WHERE fecha >= ? AND fecha <= ? GROUP BY mes, tipo",
            (desde, hasta),
        )
        filas_animales = self.query(
            "SELECT strftime('%Y-%m', fecha) AS mes, UPPER(tipo_movimiento) AS tipo_movimiento, "
            "SUM(COALESCE(precio, 0)) AS total FROM movimientos "
            "WHERE fecha >= ? AND fecha <= ? AND precio IS NOT NULL AND precio > 0 "
            "GROUP BY mes, tipo_movimiento",
            (desde, hasta),
        )
        por_mes: dict[str, dict] = {}

        def _mes(m):
            return por_mes.setdefault(m, {"mes": m, "ingresos": 0.0, "egresos": 0.0})

        for f in filas_finanzas:
            if not f["mes"]:
                continue
            fila = _mes(f["mes"])
            total = float(f["total"] or 0.0)
            if (f["tipo"] or "").upper() == "INGRESO":
                fila["ingresos"] += total
            else:
                fila["egresos"] += total
        for f in filas_animales:
            if not f["mes"]:
                continue
            fila = _mes(f["mes"])
            total = float(f["total"] or 0.0)
            if f["tipo_movimiento"] == "VENTA":
                fila["ingresos"] += total
            elif f["tipo_movimiento"] == "COMPRA":
                fila["egresos"] += total

        filas = sorted(por_mes.values(), key=lambda x: x["mes"])
        for fila in filas:
            fila["ingresos"] = round(fila["ingresos"], 2)
            fila["egresos"] = round(fila["egresos"], 2)
            fila["utilidad"] = round(fila["ingresos"] - fila["egresos"], 2)
        return filas

    def kpis_financieros(self, desde: str, hasta: str) -> dict:
        """KPIs Fase 2 de Finanzas: costo por litro de leche, margen de
        utilidad, costo por cabeza y costo por kg de carne vendida.

        El costo por kg de carne es una APROXIMACIÓN: no se registra el peso
        del animal en el momento de la venta, así que se usa el último
        pesaje conocido antes de esa fecha. Ventas sin ningún pesaje previo
        quedan excluidas del cálculo (se reportan aparte en
        ``ventas_sin_peso`` para que quede claro que el número es parcial).

        Costos reales (Fase 6): los gastos del periodo se reparten entre
        leche y carne (compras de animales completas a carne; el resto según
        la parte del hato que son vacas en ordeño) en vez de dividir el total
        de gastos entre los litros y otra vez entre los kg."""
        resumen = self.resumen_finanzas(desde, hasta)
        total_ingresos = resumen["total_ingresos"]
        total_egresos = resumen["total_egresos"]

        # Litros del tanque (filas sin animal). Los controles por vaca son
        # una muestra del mismo ordeño: sumarlos al tanque duplicaba la
        # leche. Solo si no hay tanque en el periodo se usan los controles.
        litros_row = self.query_one(
            "SELECT SUM(CASE WHEN animal_id IS NULL THEN litros END) AS tanque, "
            "SUM(CASE WHEN animal_id IS NOT NULL THEN litros END) AS controles "
            "FROM produccion_leche WHERE fecha >= ? AND fecha <= ?",
            (desde, hasta),
        )
        litros_tanque = float(litros_row["tanque"] or 0.0) if litros_row else 0.0
        litros_controles = float(litros_row["controles"] or 0.0) if litros_row else 0.0
        litros_producidos = litros_tanque if litros_tanque > 0 else litros_controles

        margen_utilidad_pct = (
            round((total_ingresos - total_egresos) / total_ingresos * 100, 1)
            if total_ingresos > 0 else None
        )

        total_activos = self.query_one("SELECT COUNT(*) AS n FROM animales WHERE estado = 'ACTIVO'")["n"]
        costo_por_cabeza = round(total_egresos / total_activos, 2) if total_activos > 0 else None

        ventas = self.query(
            "SELECT animal_id, fecha FROM movimientos "
            "WHERE fecha >= ? AND fecha <= ? AND UPPER(tipo_movimiento) = 'VENTA' AND animal_id IS NOT NULL",
            (desde, hasta),
        )
        kg_total = 0.0
        ventas_con_peso = 0
        ventas_sin_peso = 0
        for v in ventas:
            p = self.query_one(
                "SELECT peso_kg FROM pesajes WHERE animal_id = ? AND fecha <= ? "
                "AND peso_kg IS NOT NULL ORDER BY fecha DESC LIMIT 1",
                (v["animal_id"], v["fecha"]),
            )
            if p and p["peso_kg"]:
                kg_total += float(p["peso_kg"])
                ventas_con_peso += 1
            else:
                ventas_sin_peso += 1

        # Desglose dinámico de ingresos y márgenes de lechería
        ing_leche_row = self.query_one(
            "SELECT SUM(monto) AS total, SUM(litros) AS total_l FROM finanzas "
            "WHERE fecha >= ? AND fecha <= ? AND tipo = 'INGRESO' AND UPPER(categoria) = 'VENTA_LECHE'",
            (desde, hasta),
        )
        ingresos_leche = float(ing_leche_row["total"] or 0.0) if ing_leche_row else 0.0
        litros_finanzas = float(ing_leche_row["total_l"] or 0.0) if ing_leche_row else 0.0
        base_litros_precio = litros_finanzas if litros_finanzas > 0 else litros_producidos
        precio_promedio_litro_leche = round(ingresos_leche / base_litros_precio, 2) if (ingresos_leche > 0 and base_litros_precio > 0) else None

        # Desglose dinámico de ingresos y márgenes de carne (ventas de ganado)
        ing_carne_row = self.query_one(
            "SELECT SUM(precio) AS total, COUNT(*) AS n FROM movimientos "
            "WHERE fecha >= ? AND fecha <= ? AND UPPER(tipo_movimiento) = 'VENTA' AND precio IS NOT NULL AND precio > 0",
            (desde, hasta),
        )
        ingresos_carne = float(ing_carne_row["total"] or 0.0) if ing_carne_row else 0.0
        animales_vendidos = int(ing_carne_row["n"] or 0) if ing_carne_row else 0

        # Costos reales: los gastos del periodo se reparten entre leche y
        # carne en vez de cargarle el total a cada una (ver engine/costeo_real.py).
        try:
            from ..engine.costeo_real import desglose_por_unidad, reparto_leche_carne
            from ..engine.lactancia import estados_lactancia
        except ImportError:  # ejecución directa
            from src.engine.costeo_real import desglose_por_unidad, reparto_leche_carne  # type: ignore
            from src.engine.lactancia import estados_lactancia  # type: ignore
        gastos_por_cat: dict[str, float] = {}
        compras_animales = 0.0
        for c in resumen["categorias"]:
            if c["tipo"] != "EGRESO":
                continue
            if c["categoria"] == "COMPRA_ANIMAL":
                compras_animales += float(c["total"] or 0.0)
            else:
                cat = str(c["categoria"] or "OTRO_EGRESO").upper()
                gastos_por_cat[cat] = gastos_por_cat.get(cat, 0.0) + float(c["total"] or 0.0)
        gastos_operativos = sum(gastos_por_cat.values())
        try:
            hoy_ref = min(date.today(), date.fromisoformat(str(hasta)[:10]))
        except ValueError:
            hoy_ref = date.today()
        try:
            vacas_ordeno = sum(
                1 for e in estados_lactancia(self, hoy_ref).values()
                if e.get("estado") in ("EN_ORDENO", "PAUSADA")
            )
        except Exception:
            logger.warning("No se pudo calcular el lote de ordeño para el reparto de costos", exc_info=True)
            vacas_ordeno = 0
        reparto = reparto_leche_carne(
            gastos_operativos, compras_animales, vacas_ordeno, total_activos,
            ingresos_leche, ingresos_carne, litros_producidos,
        )
        fraccion_leche = reparto["fraccion_leche"]
        costo_por_litro_leche = (
            round(reparto["costo_leche"] / litros_producidos, 2)
            if (litros_producidos > 0 and total_egresos > 0) else None
        )
        costo_por_kg_carne = (
            round(reparto["costo_carne"] / kg_total, 2)
            if (kg_total > 0 and total_egresos > 0) else None
        )
        desglose_litro = desglose_por_unidad(gastos_por_cat, fraccion_leche, litros_producidos)
        desglose_kg = desglose_por_unidad(
            gastos_por_cat, 1 - fraccion_leche, kg_total, extra={"COMPRA_ANIMAL": compras_animales},
        )

        precio_promedio_kg_carne = round(ingresos_carne / kg_total, 2) if (ingresos_carne > 0 and kg_total > 0) else None
        precio_promedio_animal = round(ingresos_carne / animales_vendidos, 2) if (ingresos_carne > 0 and animales_vendidos > 0) else None
        margen_por_litro_leche = round(precio_promedio_litro_leche - costo_por_litro_leche, 2) if (precio_promedio_litro_leche is not None and costo_por_litro_leche is not None) else None
        margen_leche_pct = round((margen_por_litro_leche / precio_promedio_litro_leche) * 100, 1) if (margen_por_litro_leche is not None and precio_promedio_litro_leche > 0) else None
        margen_por_kg_carne = round(precio_promedio_kg_carne - costo_por_kg_carne, 2) if (precio_promedio_kg_carne is not None and costo_por_kg_carne is not None) else None
        margen_carne_pct = round((margen_por_kg_carne / precio_promedio_kg_carne) * 100, 1) if (margen_por_kg_carne is not None and precio_promedio_kg_carne > 0) else None

        return {
            "litros_producidos": round(litros_producidos, 1),
            "costo_por_litro_leche": costo_por_litro_leche,
            "ingresos_leche": ingresos_leche,
            "precio_promedio_litro_leche": precio_promedio_litro_leche,
            "margen_por_litro_leche": margen_por_litro_leche,
            "margen_leche_pct": margen_leche_pct,
            "margen_utilidad_pct": margen_utilidad_pct,
            "total_activos": total_activos,
            "costo_por_cabeza": costo_por_cabeza,
            "kg_carne_estimados": round(kg_total, 1),
            "ventas_con_peso": ventas_con_peso,
            "ventas_sin_peso": ventas_sin_peso,
            "ingresos_carne": ingresos_carne,
            "animales_vendidos": animales_vendidos,
            "precio_promedio_kg_carne": precio_promedio_kg_carne,
            "precio_promedio_animal": precio_promedio_animal,
            "costo_por_kg_carne": costo_por_kg_carne,
            "margen_por_kg_carne": margen_por_kg_carne,
            "margen_carne_pct": margen_carne_pct,
            "gastos_operativos": round(gastos_operativos, 2),
            "compras_animales": round(compras_animales, 2),
            "costo_leche_total": reparto["costo_leche"],
            "costo_carne_total": reparto["costo_carne"],
            "reparto_leche_pct": round(fraccion_leche * 100, 1),
            "reparto_metodo": reparto["metodo"],
            "vacas_ordeno": vacas_ordeno,
            "sin_gastos": total_egresos <= 0,
            "desglose_costo_litro": desglose_litro,
            "desglose_costo_kg": desglose_kg,
            "flujo_mensual": self.flujo_caja_mensual(desde, hasta),
        }

    def registrar_recordatorio(self, mensaje: str, fecha_programada=None, hora=None,
                               creado_por=None, creado_por_nombre=None,
                               asignado_a=None, asignado_a_id=None,
                               tipo_objetivo=None, animal_tag=None, potrero_nombre=None,
                               tipo_tarea=None, prioridad="NORMAL") -> int:
        return self.insert("recordatorios_programados", dict(
            mensaje=mensaje, fecha_programada=iso(fecha_programada) if fecha_programada else None,
            hora=hora, creado_por=creado_por, creado_por_nombre=creado_por_nombre,
            estado="PENDIENTE", creado_en=self._ahora(),
            asignado_a=asignado_a, asignado_a_id=asignado_a_id,
            tipo_objetivo=tipo_objetivo, animal_tag=animal_tag, potrero_nombre=potrero_nombre,
            tipo_tarea=tipo_tarea, prioridad=prioridad or "NORMAL",
        ))

    def listar_recordatorios_pendientes(self, fecha=None) -> list:
        if fecha is not None:
            return self.query(
                "SELECT * FROM recordatorios_programados WHERE estado='PENDIENTE' AND fecha_programada = ? ORDER BY hora, id", (iso(fecha),)
            )
        return self.query("SELECT * FROM recordatorios_programados WHERE estado='PENDIENTE' ORDER BY fecha_programada, hora, id")

    def completar_recordatorio(self, rid: int, completado_por: str = None,
                               completado_por_id: int = None,
                               notas_completado: str = None,
                               foto_completado: str = None) -> bool:
        cur = self.conn.execute(
            """UPDATE recordatorios_programados
               SET estado = 'REALIZADO',
                   completado_en = ?,
                   completado_por = ?,
                   completado_por_id = ?,
                   notas_completado = ?,
                   foto_completado = ?
               WHERE id = ?""",
            (self._ahora(), completado_por, completado_por_id, notas_completado, foto_completado, rid),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def marcar_enviado(self, rid: int) -> bool:
        cur = self.conn.execute(
            "UPDATE recordatorios_programados SET estado='REALIZADO', completado_en=? WHERE id = ?",
            (self._ahora(), rid,),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def eliminar_evento(self, tipo: str, eid: int, user_id: Optional[int] = None) -> dict:
        """Elimina un evento zootécnico o de campo registrado por su tipo e ID.
        Solo invocable por el rol OWNER.
        Restaura estados derivados si aplica (ej. muerte -> ACTIVO, traslado -> potrero anterior).
        """
        t = (tipo or "").strip().lower()
        if t in ("parto", "partos", "gemelar", "aborto", "reabsorcion", "momificacion", "maceracion", "muerte_fetal"):
            fila = self.query_one("SELECT * FROM partos WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Parto #{eid} no encontrado."}
            vaca_id = fila["vaca_id"]
            cria_id = fila["id_cria"]
            fecha_parto = fila["fecha"]
            self.conn.execute("DELETE FROM partos WHERE id = ?", (eid,))
            # Si el parto creó una cría recién registrada sin otros eventos en el sistema, eliminarla
            if cria_id:
                try:
                    n_pes = self.query_one("SELECT COUNT(*) AS c FROM pesajes WHERE animal_id = ?", (cria_id,))["c"]
                    n_trat = self.query_one("SELECT COUNT(*) AS c FROM tratamientos WHERE animal_id = ?", (cria_id,))["c"]
                    n_tras = self.query_one("SELECT COUNT(*) AS c FROM traslados WHERE animal_id = ?", (cria_id,))["c"]
                    n_part = self.query_one("SELECT COUNT(*) AS c FROM partos WHERE (vaca_id = ? OR id_cria = ?) AND id != ?", (cria_id, cria_id, eid))["c"]
                    if n_pes == 0 and n_trat == 0 and n_tras == 0 and n_part == 0:
                        self.conn.execute("DELETE FROM animales WHERE id_animal = ?", (cria_id,))
                except Exception:
                    pass
            # Limpiar alertas reproductivas derivadas pendientes
            try:
                self.conn.execute(
                    "DELETE FROM alertas WHERE animal_id = ? AND tipo_alerta IN ('palpacion_d60', 'eco_d35', 'secado', 'parto_inminente') AND fecha_programada >= ?",
                    (vaca_id, fecha_parto),
                )
            except Exception:
                pass
            self.conn.commit()
            return {"ok": True, "tipo": "parto", "id": eid, "mensaje": f"Parto #{eid} eliminado correctamente."}

        elif t in ("pesaje", "pesajes"):
            fila = self.query_one("SELECT * FROM pesajes WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Pesaje #{eid} no encontrado."}
            self.conn.execute("DELETE FROM pesajes WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "pesaje", "id": eid, "mensaje": f"Pesaje #{eid} eliminado correctamente."}

        elif t in ("tratamiento", "tratamientos"):
            fila = self.query_one("SELECT * FROM tratamientos WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Tratamiento #{eid} no encontrado."}
            self.conn.execute("DELETE FROM tratamientos WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "tratamiento", "id": eid, "mensaje": f"Tratamiento #{eid} eliminado correctamente."}

        elif t == "traslado_lote":
            # Deshacer un lote entero (renglón agrupado de Últimos eventos).
            ids = self.traslados_del_lote(eid)
            if not ids:
                return {"ok": False, "error": f"Traslado #{eid} no encontrado."}
            for tid in ids:
                self.eliminar_evento("traslado", tid, user_id=user_id)
            return {"ok": True, "tipo": "traslado_lote", "id": eid, "borrados": len(ids),
                    "mensaje": f"Traslado de {len(ids)} animales eliminado y potreros restaurados."}

        elif t in ("traslado", "traslados"):
            fila = self.query_one("SELECT * FROM traslados WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Traslado #{eid} no encontrado."}
            aid = fila["animal_id"]
            orig_id = fila["potrero_origen"]
            self.conn.execute("DELETE FROM traslados WHERE id = ?", (eid,))
            # Si era el último traslado, restaurar al potrero previo (origen)
            if aid and orig_id:
                ult = self.query_one("SELECT potrero_destino FROM traslados WHERE animal_id = ? ORDER BY fecha DESC, id DESC LIMIT 1", (aid,))
                nuevo_pot = ult["potrero_destino"] if ult else orig_id
                self.conn.execute("UPDATE animales SET potrero_id = ? WHERE id_animal = ?", (nuevo_pot, aid))
            self.conn.commit()
            return {"ok": True, "tipo": "traslado", "id": eid, "mensaje": f"Traslado #{eid} eliminado y potrero restaurado."}

        elif t in ("servicio", "servicios"):
            fila = self.query_one("SELECT * FROM servicios WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Servicio #{eid} no encontrado."}
            vid = fila["vaca_id"]
            f_serv = fila["fecha"]
            self.conn.execute("DELETE FROM servicios WHERE id = ?", (eid,))
            try:
                self.conn.execute(
                    "DELETE FROM alertas WHERE animal_id = ? AND tipo_alerta IN ('eco_d35', 'palpacion_d60', 'fep') AND fecha_programada >= ?",
                    (vid, f_serv),
                )
            except Exception:
                pass
            self.conn.commit()
            return {"ok": True, "tipo": "servicio", "id": eid, "mensaje": f"Servicio #{eid} eliminado correctamente."}

        elif t in ("celo", "celos"):
            fila = self.query_one("SELECT * FROM celos WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Celo #{eid} no encontrado."}
            self.conn.execute("DELETE FROM celos WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "celo", "id": eid, "mensaje": f"Celo #{eid} eliminado correctamente."}

        elif t in ("muerte", "muertes"):
            fila = self.query_one("SELECT * FROM muertes WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Muerte #{eid} no encontrada."}
            aid = fila["animal_id"]
            self.conn.execute("DELETE FROM muertes WHERE id = ?", (eid,))
            if aid:
                self.conn.execute("UPDATE animales SET estado = 'ACTIVO' WHERE id_animal = ? AND estado IN ('MUERTO', 'HISTORICO')", (aid,))
            self.conn.commit()
            return {"ok": True, "tipo": "muerte", "id": eid, "mensaje": f"Registro de muerte #{eid} eliminado y animal restaurado a ACTIVO."}

        elif t in ("movimiento", "movimientos", "venta", "descarte", "compra"):
            fila = self.query_one("SELECT * FROM movimientos WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Movimiento #{eid} no encontrado."}
            aid = fila["animal_id"]
            self.conn.execute("DELETE FROM movimientos WHERE id = ?", (eid,))
            if aid and str(fila["tipo_movimiento"] or "").strip().upper() == "COMPRA":
                # Deshacer una compra: el animal se creó con ella. Si no tiene
                # nada más registrado, se borra para que no quede en el hato
                # un animal que nunca llegó; si ya tiene historia, se deja.
                if self._animal_solo_de_compra(aid):
                    try:
                        self.conn.execute("DELETE FROM pesajes WHERE animal_id = ? AND evento = 'PESAJE_COMPRA'", (aid,))
                        for tabla_aux in ("consultas_animal", "alertas", "composicion_racial", "fotos"):
                            try:
                                self.conn.execute(f"DELETE FROM {tabla_aux} WHERE animal_id = ?", (aid,))
                            except sqlite3.OperationalError:
                                pass
                        self.conn.execute("DELETE FROM animales WHERE id_animal = ?", (aid,))
                    except sqlite3.IntegrityError:
                        # Otra tabla lo sigue usando: el animal se queda.
                        self.conn.commit()
                        return {"ok": True, "tipo": "movimiento", "id": eid,
                                "mensaje": f"Compra #{eid} eliminada. El animal sigue en el inventario porque ya tiene otros registros."}
                    self.conn.commit()
                    return {"ok": True, "tipo": "movimiento", "id": eid,
                            "mensaje": f"Compra #{eid} eliminada y el animal comprado sale del inventario."}
                self.conn.commit()
                return {"ok": True, "tipo": "movimiento", "id": eid,
                        "mensaje": f"Compra #{eid} eliminada. El animal sigue en el inventario porque ya tiene otros registros."}
            if aid:
                self.conn.execute("UPDATE animales SET estado = 'ACTIVO' WHERE id_animal = ? AND estado IN ('VENDIDO', 'DESCARTE', 'HISTORICO')", (aid,))
            self.conn.commit()
            return {"ok": True, "tipo": "movimiento", "id": eid, "mensaje": f"Movimiento #{eid} eliminado y animal restaurado a ACTIVO."}

        elif t in ("destete", "destetes"):
            fila = self.query_one("SELECT * FROM destetes WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Destete #{eid} no encontrado."}
            self.conn.execute("DELETE FROM destetes WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "destete", "id": eid, "mensaje": f"Destete #{eid} eliminado correctamente."}

        elif t in ("secado", "secados"):
            fila = self.query_one("SELECT * FROM secados WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Secado #{eid} no encontrado."}
            self.conn.execute("DELETE FROM secados WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "secado", "id": eid, "mensaje": f"Secado #{eid} eliminado correctamente."}

        elif t in ("diagnostico", "diagnosticos", "diagnosticos_gestacion"):
            fila = self.query_one("SELECT * FROM diagnosticos_gestacion WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Diagnóstico #{eid} no encontrado."}
            self.conn.execute("DELETE FROM diagnosticos_gestacion WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "diagnostico", "id": eid, "mensaje": f"Diagnóstico #{eid} eliminado correctamente."}

        elif t in ("tarea", "tareas", "recordatorio", "recordatorios", "recordatorios_programados"):
            fila = self.query_one("SELECT * FROM recordatorios_programados WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Tarea/Recordatorio #{eid} no encontrado."}
            self.conn.execute("DELETE FROM recordatorios_programados WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "tarea", "id": eid, "mensaje": f"Tarea/Recordatorio #{eid} eliminado correctamente."}

        elif t in ("leche", "produccion_leche"):
            fila = self.query_one("SELECT * FROM produccion_leche WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Control de leche #{eid} no encontrado."}
            self.conn.execute("DELETE FROM produccion_leche WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "leche", "id": eid, "mensaje": f"Control de leche #{eid} eliminado correctamente."}

        elif t in ("gasto", "gastos", "ingreso", "ingresos", "finanza", "finanzas"):
            fila = self.query_one("SELECT * FROM gastos WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Registro financiero #{eid} no encontrado."}
            self.conn.execute("DELETE FROM gastos WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "gasto", "id": eid, "mensaje": f"Registro financiero #{eid} eliminado correctamente."}

        elif t in ("pausa_ordeno", "reanudar_ordeno"):
            # Pausa / reanudación temporal de ordeño (tiempo de no ordeñarse,
            # distinto del secado definitivo). Al eliminarla, la vaca vuelve a
            # contarse como ordeñándose (pierde el "en pausa" abierto).
            fila = self.query_one("SELECT * FROM pausas_ordeno WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Pausa de ordeño #{eid} no encontrada."}
            self.conn.execute("DELETE FROM pausas_ordeno WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "pausa_ordeno", "id": eid,
                    "mensaje": f"Pausa de ordeño #{eid} eliminada (la vaca vuelve a ser ordeñándose)."}

        elif t in ("condicion_corporal", "condicion"):
            fila = self.query_one("SELECT * FROM condicion_corporal WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Condición corporal #{eid} no encontrada."}
            self.conn.execute("DELETE FROM condicion_corporal WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "condicion_corporal", "id": eid, "mensaje": f"Condición corporal #{eid} eliminada correctamente."}

        elif t in ("pluviometria", "lluvia"):
            fila = self.query_one("SELECT * FROM pluviometria WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Registro pluviométrico #{eid} no encontrado."}
            self.conn.execute("DELETE FROM pluviometria WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "pluviometria", "id": eid, "mensaje": f"Registro pluviométrico #{eid} eliminado correctamente."}

        elif t in ("aforo", "aforos", "aforos_historico"):
            fila = self.query_one("SELECT * FROM aforos_historico WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Aforo #{eid} no encontrado."}
            self.conn.execute("DELETE FROM aforos_historico WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "aforo", "id": eid, "mensaje": f"Aforo #{eid} eliminado correctamente."}

        elif t in ("lote_iatf", "lotes_iatf", "iatf"):
            fila = self.query_one("SELECT * FROM lotes_iatf WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Lote IATF #{eid} no encontrado."}
            self.conn.execute("DELETE FROM lote_iatf_animales WHERE lote_id = ?", (eid,))
            self.conn.execute("DELETE FROM lotes_iatf WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "lote_iatf", "id": eid, "mensaje": f"Lote IATF #{eid} eliminado correctamente."}

        elif t in ("inseminador", "inseminadores"):
            fila = self.query_one("SELECT * FROM inseminadores WHERE id = ?", (eid,))
            if not fila:
                return {"ok": False, "error": f"Inseminador #{eid} no encontrado."}
            self.conn.execute("UPDATE inseminadores SET activo = 0 WHERE id = ?", (eid,))
            self.conn.commit()
            return {"ok": True, "tipo": "inseminador", "id": eid, "mensaje": f"Inseminador #{eid} desactivado correctamente."}

        else:
            return {"ok": False, "error": f"Tipo de evento no soportado para eliminación: '{tipo}'."}

    def registrar_leche(self, animal_tag, fecha=None, litros=None,
                        notas=None, registrado_por=None) -> int:
        if animal_tag is None:
            animal_id = None
        else:
            animal_id = self.resolve_animal(animal_tag, crear=True, sexo="Hembra")
        f = iso(fecha)
        # Mismo animal + misma fecha + mismos litros: nota reenviada, no dos
        # controles de leche reales idénticos el mismo día (el control es
        # semanal, no diario, así que esto casi nunca choca con un dato real).
        existente = self._id_si_ya_existe("produccion_leche", {
            "animal_id": animal_id, "fecha": f, "litros": litros,
        })
        if existente:
            return existente
        return self.insert("produccion_leche", dict(
            animal_id=animal_id, fecha=f, litros=litros, notas=notas,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))

    def ultima_leche(self, animal_tag_or_id) -> Optional[sqlite3.Row]:
        aid = self.resolve_animal(animal_tag_or_id)
        if aid is None:
            return None
        return self.query_one(
            "SELECT * FROM produccion_leche WHERE animal_id = ? ORDER BY fecha DESC LIMIT 1", (aid,)
        )

    def historial_leche(self, animal_tag_or_id) -> list[sqlite3.Row]:
        aid = self.resolve_animal(animal_tag_or_id)
        if aid is None:
            return []
        return self.query(
            "SELECT * FROM produccion_leche WHERE animal_id = ? ORDER BY fecha", (aid,)
        )

    # ------------------------------------------------------------------ #
    # Condición Corporal (escala 1.0 - 5.0)
    # ------------------------------------------------------------------ #
    def registrar_condicion_corporal(self, animal_tag, fecha=None, valor=None,
                                     notas=None, registrado_por=None,
                                     creado_en=None) -> int:
        aid = self.resolve_animal(animal_tag, crear=True)
        f = iso(fecha)
        try:
            val_float = float(valor) if valor is not None else None
        except (ValueError, TypeError):
            val_float = None
        existente = self.query_one(
            "SELECT id FROM condicion_corporal WHERE animal_id = ? AND fecha = ? AND valor = ? LIMIT 1",
            (aid, f, val_float),
        )
        if existente:
            return existente["id"]
        return self.insert("condicion_corporal", dict(
            animal_id=aid, fecha=f, valor=val_float, notas=notas,
            creado_en=creado_en or self._ahora(), registrado_por=registrado_por,
        ))

    def ultima_condicion_corporal(self, animal_tag_or_id) -> Optional[sqlite3.Row]:
        aid = self.resolve_animal(animal_tag_or_id)
        if aid is None:
            return None
        return self.query_one(
            "SELECT * FROM condicion_corporal WHERE animal_id = ? ORDER BY fecha DESC LIMIT 1", (aid,)
        )

    def historial_condicion_corporal(self, animal_tag_or_id) -> list[sqlite3.Row]:
        aid = self.resolve_animal(animal_tag_or_id)
        if aid is None:
            return []
        return self.query(
            "SELECT * FROM condicion_corporal WHERE animal_id = ? ORDER BY fecha", (aid,)
        )

    # ------------------------------------------------------------------ #
    # Inventario de Pajuelas / Semen y Termo
    # ------------------------------------------------------------------ #
    def registrar_pajuela_inventario(self, codigo_toro: str, raza: Optional[str] = None,
                                     procedencia: Optional[str] = None, canastilla: Optional[str] = None,
                                     cantidad: int = 0, costo: float = 0.0,
                                     fecha_ingreso: Optional[str] = None,
                                     estado: Optional[str] = None) -> int:
        cod = codigo_toro.strip()
        f_iso = iso(fecha_ingreso)
        if estado is not None:
            estado_calc = "INACTIVO" if str(estado).strip().upper() in ("INACTIVO", "INACTIVA", "AGOTADO", "AGOTADA", "USADA", "USADO") else "ACTIVO"
        else:
            estado_calc = "INACTIVO" if (f_iso and f_iso < "2022-01-01") else "ACTIVO"

        existente = self.query_one(
            "SELECT id, estado FROM pajuelas_inventario WHERE codigo_toro = ? LIMIT 1",
            (cod,),
        )
        if existente:
            est_final = estado_calc if estado is not None else (existente["estado"] or "ACTIVO")
            self.conn.execute(
                """
                UPDATE pajuelas_inventario
                SET raza = COALESCE(?, raza),
                    procedencia = COALESCE(?, procedencia),
                    canastilla = COALESCE(?, canastilla),
                    cantidad = ?,
                    costo = ?,
                    fecha_ingreso = COALESCE(?, fecha_ingreso),
                    estado = ?
                WHERE id = ?
                """,
                (raza, procedencia, canastilla, cantidad, costo, f_iso, est_final, existente["id"]),
            )
            return existente["id"]
        return self.insert("pajuelas_inventario", dict(
            codigo_toro=cod, raza=raza, procedencia=procedencia,
            canastilla=canastilla, cantidad=cantidad, costo=costo,
            fecha_ingreso=f_iso, estado=estado_calc, creado_en=self._ahora(),
        ))

    registrar_pajilla_inventario = registrar_pajuela_inventario

    def listar_pajuelas_inventario(self, solo_con_saldo: bool = False) -> list[sqlite3.Row]:
        if solo_con_saldo:
            return self.query("SELECT * FROM pajuelas_inventario WHERE cantidad > 0 ORDER BY codigo_toro")
        return self.query("SELECT * FROM pajuelas_inventario ORDER BY codigo_toro")

    listar_pajillas_inventario = listar_pajuelas_inventario

    def registrar_consulta_animal(self, animal_tag_or_id, hoy=None) -> None:
        """Marca ``animal_tag_or_id`` como consultado ahora (para el panel de
        últimas consultas). No crea el animal si no existe; una consulta a un
        tag inexistente simplemente no deja rastro."""
        aid = self.resolve_animal(animal_tag_or_id, crear=False)
        if aid is None:
            return
        momento = iso(hoy) if hoy is not None else self._ahora()
        self.conn.execute(
            "INSERT OR REPLACE INTO consultas_animal (animal_id, ultima_fecha) VALUES (?, ?)",
            (aid, momento),
        )
        self.conn.commit()

    def ultimas_consultas_animal(self, limite: int = 4) -> list[sqlite3.Row]:
        """Últimos animales activos consultados, más reciente primero."""
        return self.query(
            """
            SELECT a.tag, c.ultima_fecha FROM consultas_animal c
            JOIN animales a ON a.id_animal = c.animal_id
            WHERE a.estado = 'ACTIVO' AND a.tag IS NOT NULL
            ORDER BY c.ultima_fecha DESC LIMIT ?
            """,
            (limite,),
        )

    def registrar_alerta(self, animal_tag, tipo_alerta, fecha_programada=None,
                         estado="PENDIENTE", descripcion=None) -> int:
        animal_id = self.resolve_animal(animal_tag) if animal_tag else None
        return self.insert("alertas", dict(
            animal_id=animal_id, tipo_alerta=tipo_alerta,
            fecha_programada=iso(fecha_programada), estado=estado,
            descripcion=descripcion,
        ))

    # ------------------------------------------------------------------ #
    # Pluviometría y Aforos Históricos (Fase 6.2)
    # ------------------------------------------------------------------ #
    def registrar_pluviometria(self, mm_lluvia: float, fecha=None,
                               estacion_o_sector: Optional[str] = None,
                               observaciones: Optional[str] = None,
                               registrado_por: Optional[int] = None) -> int:
        """Registra una medición pluviométrica (precipitación en mm)."""
        f = iso(fecha) or date.today().isoformat()
        return self.insert("pluviometria", dict(
            fecha=f,
            mm_lluvia=float(mm_lluvia),
            estacion_o_sector=estacion_o_sector.strip() if estacion_o_sector else None,
            observaciones=observaciones.strip() if observaciones else None,
            creado_en=self._ahora(),
            registrado_por=registrado_por,
        ))

    def obtener_pluviometria(self, limite: int = 30) -> list[sqlite3.Row]:
        """Obtiene las mediciones de lluvia más recientes."""
        return self.query(
            "SELECT * FROM pluviometria ORDER BY fecha DESC, id DESC LIMIT ?",
            (limite,),
        )

    def acumulado_lluvia(self, desde: Optional[str] = None, hasta: Optional[str] = None,
                         dias: Optional[int] = None, hoy: Optional[date] = None) -> float:
        """Calcula los mm totales de lluvia acumulada en un rango o últimos N días."""
        ref = hoy or date.today()
        if dias is not None:
            f_desde = iso(add_days(ref, -dias))
            f_hasta = iso(ref)
        else:
            f_desde = iso(desde) or "0001-01-01"
            f_hasta = iso(hasta) or iso(ref)

        row = self.query_one(
            "SELECT SUM(mm_lluvia) AS total_mm FROM pluviometria WHERE fecha >= ? AND fecha <= ?",
            (f_desde, f_hasta),
        )
        if row and row["total_mm"] is not None:
            return float(row["total_mm"])
        return 0.0

    def resumen_pluviometrico(self, hoy: Optional[date] = None) -> dict:
        """Calcula métricas clave de lluvia: hoy, últimos 7 días, 30 días, mes actual y clasificación estacional."""
        ref = hoy or date.today()
        f_hoy = iso(ref)
        primer_dia_mes = date(ref.year, ref.month, 1)

        lluvia_hoy = self.acumulado_lluvia(desde=f_hoy, hasta=f_hoy, hoy=ref)
        lluvia_7d = self.acumulado_lluvia(dias=7, hoy=ref)
        lluvia_30d = self.acumulado_lluvia(dias=30, hoy=ref)
        lluvia_mes = self.acumulado_lluvia(desde=iso(primer_dia_mes), hasta=f_hoy, hoy=ref)
        lluvia_anio = self.acumulado_lluvia(desde=f"{ref.year}-01-01", hasta=f_hoy, hoy=ref)

        # Clasificación estacional según precipitación mensual (30 días). El factor de
        # crecimiento usa la misma fórmula continua que ClimaIDEAM.clasificar_estacionalidad()
        # (factor_ajuste_clima), para que /clima y /balance_forrajero nunca muestren un
        # ajuste climático distinto para la misma lluvia — antes esta tabla tenía sus
        # propios 3 valores fijos (1.2/0.85/0.5) independientes de esa fórmula.
        from ..engine.pasture_engine import factor_ajuste_clima
        factor_crecimiento = round(factor_ajuste_clima(lluvia_30d), 2)
        if lluvia_30d >= 150.0:
            estacion = "ÉPOCA DE LLUVIAS (Alta Oferta)"
            icono = "🌧️"
        elif lluvia_30d >= 50.0:
            estacion = "TRANSICIÓN (Oferta Moderada)"
            icono = "⛅"
        else:
            estacion = "ÉPOCA SECA / VERANO (Oferta Restringida)"
            icono = "☀️"

        # Estimado satelital de referencia (Fase D, CHIRPS vía Earth Engine). CHIRPS
        # tiene su propia latencia (~30-45 días) así que `fecha` (el fin de la ventana
        # de 30 días que cubre el dato) siempre está semanas atrás por diseño — eso
        # NO significa que el dato esté obsoleto. Lo que sí indica obsolescencia es que
        # el job semanal (`creado_en`) lleve mucho sin correr, por eso se compara contra
        # esa marca de tiempo y no contra `fecha`.
        satelital_mm = satelital_dias = satelital_fecha = satelital_fuente = None
        satelital = self.ultima_lectura_lluvia_satelital()
        if satelital:
            creado_en = satelital["creado_en"]
            # `creado_en` es un timestamp ISO completo ("...T17:39:07"); to_date()
            # solo reconoce fechas puras, por eso se recorta a los primeros 10 caracteres.
            fecha_job = to_date(creado_en[:10] if creado_en else None) or to_date(satelital["fecha"])
            if fecha_job and (ref - fecha_job).days <= 10:
                satelital_mm = satelital["mm_estimado"]
                satelital_dias = satelital["dias_acumulados"]
                satelital_fecha = satelital["fecha"]
                satelital_fuente = satelital["fuente"]

        return {
            "hoy_mm": lluvia_hoy,
            "ultimos_7d_mm": lluvia_7d,
            "ultimos_30d_mm": lluvia_30d,
            "mes_actual_mm": lluvia_mes,
            "anio_actual_mm": lluvia_anio,
            "estacion": estacion,
            "factor_crecimiento": factor_crecimiento,
            "icono": icono,
            "satelital_mm": satelital_mm,
            "satelital_dias": satelital_dias,
            "satelital_fecha": satelital_fecha,
            "satelital_fuente": satelital_fuente,
        }

    def registrar_aforo(self, potrero_id_o_nom, aforo_kg_m2: float, fecha=None,
                        pct_ms: float = 22.0, observaciones: Optional[str] = None,
                        registrado_por: Optional[int] = None) -> int:
        """Registra un muestreo de aforo en la tabla histórica y actualiza el potrero."""
        pot_id = None
        if isinstance(potrero_id_o_nom, int):
            pot_id = potrero_id_o_nom
        else:
            pot_row = self.query_one(
                "SELECT id FROM potreros WHERE nombre = ? OR UPPER(nombre) = UPPER(?) OR codigo = ? LIMIT 1",
                (str(potrero_id_o_nom), str(potrero_id_o_nom), str(potrero_id_o_nom)),
            )
            if pot_row:
                pot_id = pot_row["id"]
            else:
                pot_id = self.registrar_potrero(nombre=str(potrero_id_o_nom))

        f = iso(fecha) or date.today().isoformat()
        aforo_val = float(aforo_kg_m2)
        pct_val = float(pct_ms) if pct_ms else 22.0

        # Actualiza el aforo vigente en la tabla potreros
        self.execute("UPDATE potreros SET aforo_kg_m2 = ? WHERE id = ?", (aforo_val, pot_id))

        return self.insert("aforos_historico", dict(
            potrero_id=pot_id,
            fecha=f,
            aforo_kg_m2=aforo_val,
            pct_ms=pct_val,
            observaciones=observaciones.strip() if observaciones else None,
            creado_en=self._ahora(),
            registrado_por=registrado_por,
        ))

    def obtener_aforos(self, potrero_id: Optional[int] = None, limite: int = 20) -> list[sqlite3.Row]:
        """Obtiene el historial de aforos registrados."""
        if potrero_id:
            return self.query(
                "SELECT a.*, p.nombre AS potrero_nombre FROM aforos_historico a "
                "JOIN potreros p ON p.id = a.potrero_id "
                "WHERE a.potrero_id = ? ORDER BY a.fecha DESC, a.id DESC LIMIT ?",
                (potrero_id, limite),
            )
        return self.query(
            "SELECT a.*, p.nombre AS potrero_nombre FROM aforos_historico a "
            "JOIN potreros p ON p.id = a.potrero_id "
            "ORDER BY a.fecha DESC, a.id DESC LIMIT ?",
            (limite,),
        )

    def _ensure_aforos_ronda_table(self) -> None:
        """Migración idempotente de la tabla de rondas Voisin (D2)."""
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS aforos_ronda ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "potrero_id INTEGER NOT NULL, "
            "fecha TEXT NOT NULL, "
            "mediciones_json TEXT NOT NULL, "
            "num_puntos INTEGER, "
            "kg_mv_promedio REAL, "
            "kg_ms_ha REAL, "
            "dias_disponibles REAL, "
            "semaforo TEXT, "
            "creado_en TEXT, "
            "registrado_por INTEGER)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_aforos_ronda_potrero_fecha "
            "ON aforos_ronda(potrero_id, fecha)"
        )
        self.conn.commit()

    def registrar_ronda_voisin(self, potrero_id_o_nom, mediciones_json, num_puntos,
                               kg_mv_promedio, dias_disponibles, semaforo,
                               kg_ms_ha_val: Optional[float] = None,
                               fecha=None, registrado_por: Optional[int] = None) -> int:
        """Registra una ronda Voisin de aforo (10-15 puntos) ya evaluada."""
        import json
        self._ensure_aforos_ronda_table()
        pot_id = None
        if isinstance(potrero_id_o_nom, int) and not isinstance(potrero_id_o_nom, bool):
            pot_id = potrero_id_o_nom
        else:
            pot_row = self.query_one(
                "SELECT id FROM potreros WHERE nombre = ? OR UPPER(nombre) = UPPER(?) OR codigo = ? LIMIT 1",
                (str(potrero_id_o_nom), str(potrero_id_o_nom), str(potrero_id_o_nom)),
            )
            pot_id = pot_row["id"] if pot_row else self.registrar_potrero(nombre=str(potrero_id_o_nom))
        f = iso(fecha) or date.today().isoformat()
        meds = mediciones_json if isinstance(mediciones_json, (list, tuple)) else [mediciones_json]
        return self.insert("aforos_ronda", dict(
            potrero_id=pot_id,
            fecha=f,
            mediciones_json=json.dumps(list(meds)),
            num_puntos=int(num_puntos),
            kg_mv_promedio=float(kg_mv_promedio),
            kg_ms_ha=float(kg_ms_ha_val) if kg_ms_ha_val is not None else None,
            dias_disponibles=float(dias_disponibles),
            semaforo=str(semaforo).strip().upper() if semaforo else None,
            creado_en=self._ahora(),
            registrado_por=registrado_por,
        ))

    def listar_rondas_voisin(self, potrero_id: Optional[int] = None, limite: int = 20) -> list[sqlite3.Row]:
        """Últimas rondas Voisin con el nombre del potrero (JOIN con potreros)."""
        self._ensure_aforos_ronda_table()
        if potrero_id:
            return self.query(
                "SELECT a.*, p.nombre AS potrero_nom FROM aforos_ronda a "
                "LEFT JOIN potreros p ON p.id = a.potrero_id "
                "WHERE a.potrero_id = ? ORDER BY a.fecha DESC, a.id DESC LIMIT ?",
                (potrero_id, limite),
            )
        return self.query(
            "SELECT a.*, p.nombre AS potrero_nom FROM aforos_ronda a "
            "LEFT JOIN potreros p ON p.id = a.potrero_id "
            "ORDER BY a.fecha DESC, a.id DESC LIMIT ?",
            (limite,),
        )

    def registrar_lectura_lluvia_satelital(
        self,
        mm_estimado: float,
        fecha: Optional[str] = None,
        dias_acumulados: int = 30,
        fuente: str = "CHIRPS (UCSB-CHG, vía Google Earth Engine)",
        registrado_por: Optional[int] = None,
    ) -> int:
        """Registra una estimación satelital de lluvia acumulada a nivel de finca."""
        fecha_iso = iso(fecha) or date.today().isoformat()
        return self.insert("monitoreo_satelital_lluvia", dict(
            fecha=fecha_iso,
            dias_acumulados=int(dias_acumulados),
            mm_estimado=float(mm_estimado),
            fuente=fuente,
            creado_en=self._ahora(),
            registrado_por=registrado_por,
        ))

    def ultima_lectura_lluvia_satelital(self) -> Optional[sqlite3.Row]:
        """Devuelve la lectura satelital de lluvia más reciente, si existe."""
        return self.query_one(
            "SELECT * FROM monitoreo_satelital_lluvia ORDER BY fecha DESC, id DESC LIMIT 1"
        )

    def guardar_climatologia_lluvia(self, dias_ventana: int, muestra: list[float],
                                    lat: Optional[float] = None, lon: Optional[float] = None) -> int:
        """Reemplaza la climatología histórica guardada para esa ventana de
        días (solo se necesita la última: no es un historial, es una caché
        de los ~30 años de CHIRPS que ya se descargaron)."""
        import json
        self.execute("DELETE FROM climatologia_lluvia_chirps WHERE dias_ventana = ?", (int(dias_ventana),))
        return self.insert("climatologia_lluvia_chirps", dict(
            dias_ventana=int(dias_ventana),
            muestra_json=json.dumps(muestra),
            lat=lat, lon=lon,
            calculado_en=self._ahora(),
        ))

    def obtener_climatologia_lluvia(self, dias_ventana: int, max_edad_dias: int = 365) -> Optional[list[float]]:
        """Muestra histórica cacheada para esa ventana, o None si no existe o
        está más vieja que `max_edad_dias` (climatología recomendada:
        refrescar ~1 vez al año para incorporar el año recién cerrado)."""
        import json
        fila = self.query_one(
            "SELECT muestra_json, calculado_en FROM climatologia_lluvia_chirps WHERE dias_ventana = ?",
            (int(dias_ventana),),
        )
        if not fila:
            return None
        try:
            calculado = to_date(fila["calculado_en"])
            if calculado and (date.today() - calculado).days > max_edad_dias:
                return None
        except Exception:
            pass
        try:
            return json.loads(fila["muestra_json"])
        except Exception:
            return None

    def registrar_spi_sequia(self, dias_ventana: int, mm_actual: Optional[float],
                             spi_valor: Optional[float], clasificacion: Optional[str],
                             fecha: Optional[str] = None) -> int:
        """Guarda el SPI calculado para una ventana (30/60/90 días) en la
        corrida semanal actual."""
        return self.insert("monitoreo_spi_sequia", dict(
            fecha=iso(fecha) or date.today().isoformat(),
            dias_ventana=int(dias_ventana),
            mm_actual=mm_actual,
            spi_valor=spi_valor,
            clasificacion=clasificacion,
            creado_en=self._ahora(),
        ))

    def ultimos_spi_sequia(self) -> list[sqlite3.Row]:
        """Última lectura de SPI por cada ventana de días (30/60/90), para el
        panel de alerta de sequía en Pasturas."""
        return self.query(
            """SELECT m.* FROM monitoreo_spi_sequia m
               INNER JOIN (
                   SELECT dias_ventana, MAX(id) AS max_id
                   FROM monitoreo_spi_sequia GROUP BY dias_ventana
               ) ult ON ult.dias_ventana = m.dias_ventana AND ult.max_id = m.id
               ORDER BY m.dias_ventana ASC"""
        )

    def registrar_lectura_ndvi(
        self,
        potrero_id_o_nom,
        ndvi_promedio: float,
        fecha: Optional[str] = None,
        ndvi_min: Optional[float] = None,
        ndvi_max: Optional[float] = None,
        biomasa_estimada_kg_ha: Optional[float] = None,
        aforo_estimado_kg_m2: Optional[float] = None,
        cobertura_nubes_pct: float = 0.0,
        fuente: str = "Sentinel-2 L2A",
        registrado_por: Optional[int] = None,
    ) -> int:
        """Registra una lectura satelital NDVI para un potrero."""
        pot_id = self.resolve_potrero(potrero_id_o_nom) if potrero_id_o_nom else None
        if not pot_id:
            # Buscar por id directo
            try:
                pot_id = int(potrero_id_o_nom)
            except (TypeError, ValueError):
                pot_id = self.registrar_potrero(nombre=str(potrero_id_o_nom))

        fecha_iso = iso(fecha) or date.today().isoformat()
        return self.insert("monitoreo_satelital_ndvi", dict(
            potrero_id=pot_id,
            fecha=fecha_iso,
            ndvi_promedio=float(ndvi_promedio),
            ndvi_min=float(ndvi_min) if ndvi_min is not None else None,
            ndvi_max=float(ndvi_max) if ndvi_max is not None else None,
            biomasa_estimada_kg_ha=float(biomasa_estimada_kg_ha) if biomasa_estimada_kg_ha is not None else None,
            aforo_estimado_kg_m2=float(aforo_estimado_kg_m2) if aforo_estimado_kg_m2 is not None else None,
            cobertura_nubes_pct=float(cobertura_nubes_pct),
            fuente=fuente,
            registrado_por=registrado_por,
        ))

    def obtener_ndvi_reciente(self, potrero_id: Optional[int] = None, limite: int = 20) -> list[sqlite3.Row]:
        """Obtiene las lecturas satelitales NDVI más recientes."""
        if potrero_id:
            return self.query(
                "SELECT n.*, p.nombre AS potrero_nombre, p.area_has "
                "FROM monitoreo_satelital_ndvi n "
                "JOIN potreros p ON p.id = n.potrero_id "
                "WHERE n.potrero_id = ? ORDER BY n.fecha DESC, n.id DESC LIMIT ?",
                (potrero_id, limite),
            )
        return self.query(
            "SELECT n.*, p.nombre AS potrero_nombre, p.area_has "
            "FROM monitoreo_satelital_ndvi n "
            "JOIN potreros p ON p.id = n.potrero_id "
            "ORDER BY n.fecha DESC, n.id DESC LIMIT ?",
            (limite,),
        )

    def resumen_ndvi_finca(self) -> dict:
        """Calcula el estado satelital consolidado de los potreros de la finca.

        Solo incluye potreros con geometría real (`geom_wkt_4326`, Fase B del
        plan geoespacial) — un potrero sin ubicación fija no puede tener NDVI
        satelital real ni de contraste. Esto excluye de paso los códigos
        legacy (numéricos/L/G) que son artefactos de una importación anterior
        y no potreros actuales de la finca (confirmado por el usuario contra
        el reporte nativo de Software Ganadero SG, ver
        docs/PLAN_GEO_SATELITAL_6.2_8.2.md sección 3.5) — antes aparecían acá
        con una simulación idéntica y engañosa.
        """
        from ..gis.sentinel_ndvi import clasificar_ndvi, estimar_aforo_kg_m2_desde_ndvi, estimar_biomasa_ms_ha

        # Obtener la última lectura de cada potrero
        query = (
            "SELECT p.id AS potrero_id, p.nombre AS potrero_nombre, p.area_has, "
            "p.dias_ocupacion, p.dias_reposo, "
            "n.fecha, n.ndvi_promedio, n.biomasa_estimada_kg_ha, n.aforo_estimado_kg_m2, "
            "n.cobertura_nubes_pct, n.fuente "
            "FROM potreros p "
            "LEFT JOIN monitoreo_satelital_ndvi n ON n.id = ("
            "  SELECT id FROM monitoreo_satelital_ndvi "
            "  WHERE potrero_id = p.id ORDER BY id DESC LIMIT 1"
            ") WHERE p.geom_wkt_4326 IS NOT NULL "
            "ORDER BY p.id ASC"
        )
        filas = self.query(query)
        if not filas:
            return {"potreros": [], "promedio_ndvi": 0.0, "categoria": "SIN DATOS"}

        potreros_res = []
        suma_ndvi = 0.0
        con_datos = 0

        for f in filas:
            ndvi_val = f["ndvi_promedio"]
            # Sin lectura real el valor se INVENTA abajo a partir de días de
            # ocupación/reposo; se marca para que el mapa no lo muestre como
            # dato de satélite.
            sin_lectura = ndvi_val is None
            if ndvi_val is None:
                # Simular o inferir a partir de ocupación/reposo
                d_ocup = f["dias_ocupacion"] or 0
                d_rep = f["dias_reposo"] or 0
                if d_ocup > 3:
                    ndvi_val = max(0.32, 0.48 - (d_ocup * 0.025))
                elif d_rep > 25:
                    ndvi_val = min(0.80, 0.55 + (d_rep * 0.006))
                else:
                    ndvi_val = 0.56

            cls_info = clasificar_ndvi(ndvi_val)
            aforo = f["aforo_estimado_kg_m2"] or estimar_aforo_kg_m2_desde_ndvi(ndvi_val)
            biomasa = f["biomasa_estimada_kg_ha"] or estimar_biomasa_ms_ha(ndvi_val)

            potreros_res.append({
                "potrero_id": f["potrero_id"],
                "potrero_nombre": f["potrero_nombre"] or f"Potrero {f['potrero_id']}",
                "area_has": f["area_has"] or 0.0,
                "fecha": f["fecha"] or date.today().isoformat(),
                "ndvi": round(ndvi_val, 3),
                "categoria": cls_info["categoria"],
                "emoji": cls_info["emoji"],
                "descripcion": cls_info["descripcion"],
                "alerta": cls_info["alerta"],
                "aforo_kg_m2": round(aforo, 2),
                "biomasa_ms_ha": round(biomasa, 1),
                "fuente": f["fuente"] or "Sentinel-2 L2A",
                "sin_lectura": sin_lectura,
            })
            suma_ndvi += ndvi_val
            con_datos += 1

        promedio = round(suma_ndvi / con_datos, 3) if con_datos > 0 else 0.0
        cls_finca = clasificar_ndvi(promedio)

        # Ordenar potreros por vigor (mayor NDVI a menor NDVI)
        potreros_ordenados = sorted(potreros_res, key=lambda x: x["ndvi"], reverse=True)

        return {
            "potreros": potreros_res,
            "ranking": potreros_ordenados,
            "promedio_ndvi": promedio,
            "categoria_finca": cls_finca["categoria"],
            "emoji_finca": cls_finca["emoji"],
            "descripcion_finca": cls_finca["descripcion"],
            "total_potreros": len(potreros_res),
            "alertas_sobrepastoreo": [p for p in potreros_res if p["alerta"]],
        }


    def registrar_foto(self, ruta: str, animal_tag=None, fecha=None,
                       caption=None, user_id=None, notas=None, ocr_text=None,
                       vista=None) -> int:
        tag_str = str(animal_tag).strip() if animal_tag else None
        animal_id = self.resolve_animal(tag_str, crear=True) if tag_str else None
        fecha_iso = iso(fecha) or date.today().isoformat()
        datos = dict(
            animal_id=animal_id, tag=tag_str, fecha=fecha_iso,
            ruta=ruta, caption=caption, user_id=user_id, notas=notas,
            ocr_text=ocr_text,
        )
        if vista:
            datos["vista"] = vista
        return self.insert("fotos", datos)

    # Lados de la galería del animal, en el orden en que se muestran.
    VISTAS_FOTO = ("IZQ", "DER", "CARA", "ATRAS")

    def marcar_foto_principal(self, animal_id: int, foto_id: int) -> bool:
        """Deja ``foto_id`` como la foto principal del animal (la de la
        ficha, Buscar por foto y Contar por potrero). Solo una por animal."""
        fila = self.query_one("SELECT id FROM fotos WHERE id = ? AND animal_id = ?", (foto_id, animal_id))
        if not fila:
            return False
        self.conn.execute("UPDATE fotos SET principal = 0 WHERE animal_id = ? AND COALESCE(principal, 0) = 1", (animal_id,))
        self.conn.execute("UPDATE fotos SET principal = 1 WHERE id = ?", (foto_id,))
        self.conn.commit()
        return True

    def fijar_principal_actual(self, animal_id: int) -> None:
        """Antes de guardar una foto de otro lado (derecho, cara, atrás):
        si el animal no tiene principal marcada, se marca la que hoy hace de
        principal (la más reciente), para que la foto nueva no la reemplace."""
        if self.query_one("SELECT 1 AS ok FROM fotos WHERE animal_id = ? AND principal = 1", (animal_id,)):
            return
        actual = self.fotos_de(animal_id, limit=1)
        if actual:
            self.marcar_foto_principal(animal_id, actual[0]["id"])

    def fotos_vistas_activos(self) -> dict[str, dict[str, str]]:
        """Foto más reciente de cada lado de los animales ACTIVOS:
        ``{ARETE_MAYÚSCULAS: {"IZQ": ruta, "CARA": ruta, ...}}``. Para ver
        los otros lados en Buscar por foto y Contar por potrero."""
        out: dict[str, dict[str, str]] = {}
        for f in self.query(
            "SELECT a.tag, f.vista, f.ruta FROM fotos f JOIN animales a ON a.id_animal = f.animal_id "
            "WHERE a.estado = 'ACTIVO' AND a.tag IS NOT NULL AND f.ruta IS NOT NULL "
            "AND f.vista IS NOT NULL ORDER BY f.id"
        ):
            vista = str(f["vista"] or "").upper()
            if vista in self.VISTAS_FOTO:
                out.setdefault(str(f["tag"]).strip().upper(), {})[vista] = f["ruta"]
        return out

    def vincular_fotos_huerfanas(self) -> int:
        """Vincula fotos existentes donde tag o animal_id sea NULL si el caption, ocr o ruta tiene un tag reconocible."""
        from ..parsers import nlp_engine as nlu
        filas = self.query(
            "SELECT id, caption, ruta, ocr_text FROM fotos "
            "WHERE animal_id IS NULL OR tag IS NULL OR UPPER(tag) = 'SIN TAG'"
        )
        vinculadas = 0
        for f in filas:
            if _es_documento_foto(f):
                continue
            cand_tag = None
            if f["caption"]:
                cand_tag = nlu.extraer_tag(f["caption"])
            if not cand_tag and f["ocr_text"]:
                cand_tag = nlu.extraer_tag(f["ocr_text"])
            if not cand_tag and f["ruta"]:
                cand_tag = nlu.extraer_tag(f["ruta"])
            if cand_tag:
                aid = self.resolve_animal(cand_tag, crear=False)
                self.conn.execute(
                    "UPDATE fotos SET tag = ?, animal_id = ? WHERE id = ?",
                    (cand_tag, aid, f["id"]),
                )
                vinculadas += 1
        if vinculadas > 0:
            self.conn.commit()
        return vinculadas

    def fotos_de(self, animal_tag_or_id, limit: int = 5) -> list[sqlite3.Row]:
        """Fotos de un animal: las vinculadas a su animal_id y, además, las
        huérfanas (animal_id IS NULL) que lo mencionan por su arete.

        El match de huérfanas usa el arete REAL del animal, nunca su id
        interno: la ficha llama con el id numérico y un LIKE '%57%' calzaba
        con el nombre de casi cualquier archivo ('factura_1760573...'), así
        que la ficha del toro T02 mostraba la foto de una factura. El arete
        debe aparecer como palabra completa ('T02' no calza en 'KT021') y las
        facturas/recibos guardados en fotos nunca cuentan como foto del animal.
        Una foto ya vinculada a OTRO animal (ej. la cría JA14-7) no se filtra
        en la ficha de JA14 porque solo se buscan huérfanas."""
        aid = self.resolve_animal(animal_tag_or_id)
        tags: list[str] = []
        if not (isinstance(animal_tag_or_id, int) and not isinstance(animal_tag_or_id, bool)):
            tags.append(str(animal_tag_or_id).strip())
        if aid is not None:
            fila = self.query_one("SELECT tag FROM animales WHERE id_animal = ?", (aid,))
            if fila and fila["tag"]:
                tags.append(str(fila["tag"]).strip())
        tags = list(dict.fromkeys(t.upper() for t in tags if t))

        candidatas: dict[int, sqlite3.Row] = {}
        if aid is not None:
            for f in self.query(
                "SELECT * FROM fotos WHERE animal_id = ? ORDER BY id DESC LIMIT ?",
                (aid, limit * 4 + 20),
            ):
                if not _es_documento_foto(f):
                    candidatas[f["id"]] = f
        for tag in tags:
            like = f"%{tag}%"
            patron = re.compile(r"(?<![A-Z0-9])" + re.escape(tag) + r"(?![A-Z0-9])")
            for f in self.query(
                "SELECT * FROM fotos WHERE animal_id IS NULL AND ("
                "   UPPER(tag) = ? OR UPPER(caption) LIKE ? "
                "   OR UPPER(ocr_text) LIKE ? OR UPPER(ruta) LIKE ?"
                ") ORDER BY id DESC LIMIT ?",
                (tag, like, like, like, limit * 4 + 20),
            ):
                if f["id"] in candidatas or _es_documento_foto(f):
                    continue
                if str(f["tag"] or "").strip().upper() == tag or any(
                    patron.search(str(f[c] or "").upper()) for c in ("caption", "ocr_text", "ruta")
                ):
                    candidatas[f["id"]] = f
        # La principal marcada va primero; después, de la más nueva a la más vieja.
        return sorted(candidatas.values(), key=lambda f: (_es_principal(f), f["id"]), reverse=True)[:limit]

    def fotos_principales_activos(self) -> dict[str, str]:
        """Foto más reciente de cada animal ACTIVO: ``{ARETE_MAYÚSCULAS: ruta}``.
        Es la galería de "Buscar por foto" (las chapetas sucias no se leen,
        pero el animal se reconoce por la foto). Mismo criterio que
        ``fotos_de`` (la ficha) en pocas consultas para todo el hato: la foto
        vinculada al animal o una huérfana que lo nombra como palabra
        completa (arete, caption, OCR o nombre del archivo). Facturas y
        recibos nunca cuentan."""
        activos = {
            str(r["tag"]).strip().upper(): r["id_animal"]
            for r in self.query("SELECT id_animal, tag FROM animales WHERE estado = 'ACTIVO' AND tag IS NOT NULL")
            if str(r["tag"] or "").strip()
        }
        if not activos:
            return {}
        por_id = {v: k for k, v in activos.items()}
        mejor: dict[str, tuple[tuple[int, int], str]] = {}

        def _poner(tag: str, fila) -> None:
            clave = (_es_principal(fila), fila["id"])
            if tag in activos and (tag not in mejor or clave > mejor[tag][0]):
                mejor[tag] = (clave, fila["ruta"])

        for f in self.query(
            "SELECT f.id, f.animal_id, f.ruta, f.caption, f.principal FROM fotos f "
            "JOIN animales a ON a.id_animal = f.animal_id "
            "WHERE a.estado = 'ACTIVO' AND f.ruta IS NOT NULL"
        ):
            if not _es_documento_foto(f) and f["animal_id"] in por_id:
                _poner(por_id[f["animal_id"]], f)
        # Huérfanas: se sacan las "palabras" de su texto (incluye las de
        # guion, ej. JA14-7) y se cruzan con los aretes activos.
        token = re.compile(r"[A-Z0-9]+(?:-[A-Z0-9]+)*")
        for f in self.query(
            "SELECT id, tag, ruta, caption, ocr_text FROM fotos "
            "WHERE animal_id IS NULL AND ruta IS NOT NULL"
        ):
            if _es_documento_foto(f):
                continue
            palabras: set[str] = set()
            if f["tag"]:
                palabras.add(str(f["tag"]).strip().upper())
            for c in ("caption", "ocr_text", "ruta"):
                for m in token.findall(str(f[c] or "").upper()):
                    palabras.add(m)
                    palabras.update(m.split("-"))
            for t in palabras:
                _poner(t, f)
        return {t: r for t, (_, r) in mejor.items()}

    def ultimas_fotos(self, limit: int = 10) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM fotos ORDER BY id DESC LIMIT ?", (limit,))

    def registrar_import_sg(self, archivo: str, conteos: dict) -> int:
        """Registra que se importó un backup de Software Ganadero: cuándo,
        qué archivo y cuántas filas nuevas/duplicadas trajo en total. Usado
        tanto por /confirmar_importar (subida manual por Telegram) como por
        el vigilante automático (copias_watcher), ya que ambos llaman a
        import_zip() -- un solo punto de registro para las dos vías."""
        nuevos = 0
        duplicados = 0
        for tabla, res in conteos.items():
            if isinstance(res, dict):
                nuevos += res.get("nuevos", 0)
                duplicados += res.get("duplicados", 0)
        # os.path.basename() depende del SO (no separa por "\" en Linux); el
        # vigilante de Windows puede pasar una ruta con backslashes aunque
        # esto corra en el VPS (Linux), así que se separa manualmente por
        # ambos separadores para quedar siempre solo con el nombre del archivo.
        nombre_archivo = str(archivo).replace("\\", "/").rsplit("/", 1)[-1]
        return self.insert("import_sg_historial", dict(
            fecha_iso=self._ahora(),
            archivo=nombre_archivo,
            nuevos=nuevos,
            duplicados=duplicados,
        ))

    def ultimo_import_sg(self) -> Optional[sqlite3.Row]:
        return self.query_one("SELECT * FROM import_sg_historial ORDER BY id DESC LIMIT 1")

    # ------------------------------------------------------------------ #
    # Consultas frecuentes
    # ------------------------------------------------------------------ #
    def ultimo_parto(self, animal_tag_or_id) -> Optional[sqlite3.Row]:
        aid = self.resolve_animal(animal_tag_or_id)
        if aid is None:
            return None
        animal = self.get_animal(aid)
        if animal and (animal["sexo"] or "").strip().lower().startswith("m"):
            # Machos nunca tienen partos propios
            return None
        return self.query_one(
            "SELECT * FROM partos WHERE vaca_id = ? AND (id_cria IS NULL OR id_cria != ?) ORDER BY fecha DESC LIMIT 1", (aid, aid)
        )

    def ultimo_servicio(self, animal_tag_or_id) -> Optional[sqlite3.Row]:
        aid = self.resolve_animal(animal_tag_or_id)
        if aid is None:
            return None
        animal = self.get_animal(aid)
        if animal and (animal["sexo"] or "").strip().lower().startswith("m"):
            # Machos nunca tienen servicios reproductivos de hembra
            return None
        return self.query_one(
            "SELECT * FROM servicios WHERE vaca_id = ? ORDER BY fecha DESC LIMIT 1", (aid,)
        )

    # ------------------------------------------------------------------ #
    # Reproducción y Diagnóstico Gestacional (Fase 5.1)
    # ------------------------------------------------------------------ #
    def registrar_diagnostico(self, vaca_tag, fecha=None, resultado="PREÑADA",
                              dias_gestacion=None, responsable=None, registrado_por=None,
                              metodo: Optional[str] = "TACTO", hallazgo: Optional[str] = None,
                              detalle: Optional[str] = None, toro_pajuela: Optional[str] = None,
                              peso_kg: Optional[float] = None, cond_corporal: Optional[float] = None) -> int:
        vaca_id = self.resolve_animal(vaca_tag, crear=True, sexo="Hembra")
        f = iso(fecha) or date.today().isoformat()
        res_str = str(resultado or "PREÑADA").strip().upper()
        if res_str in ("PRENADA", "PREÑADA", "CONFIRMADA", "POSITIVA", "GESTANTE"):
            res_norm = "PREÑADA"
        elif res_str in ("VACIA", "VACÍA", "ABIERTA", "NEGATIVA", "NO PREÑADA", "NO PRENADA"):
            res_norm = "VACIA"
        else:
            res_norm = res_str

        dias_g = int(dias_gestacion) if (dias_gestacion is not None and str(dias_gestacion).isdigit()) else None
        metodo_norm = str(metodo or "TACTO").strip().upper()

        existente = self._id_si_ya_existe("diagnosticos_gestacion", {
            "vaca_id": vaca_id, "fecha": f, "resultado": res_norm,
        })
        if existente:
            return existente

        diag_id = self.insert("diagnosticos_gestacion", dict(
            vaca_id=vaca_id, fecha=f, resultado=res_norm,
            dias_gestacion=dias_g, metodo=metodo_norm,
            hallazgo=(hallazgo or "").strip() or None,
            detalle=(detalle or "").strip() or None,
            toro_pajuela=(toro_pajuela or "").strip() or None,
            responsable=responsable,
            creado_en=self._ahora(), registrado_por=registrado_por,
        ))

        # Registrar simultáneamente peso y/o condición corporal si se suministraron (workflow Software Ganadero)
        if peso_kg is not None:
            try:
                p_val = float(peso_kg)
                if p_val > 0:
                    self.registrar_pesaje(
                        animal_tag_or_id=vaca_id,
                        peso_kg=p_val,
                        fecha=f,
                        evento=f"PESAJE_{metodo_norm}",
                        notas=f"Pesaje durante examen ginecológico ({metodo_norm})",
                        registrado_por=registrado_por,
                    )
            except Exception as e_peso:
                logger.warning("No se pudo registrar pesaje asociado al diagnóstico: %s", e_peso)

        if cond_corporal is not None:
            try:
                cc_val = float(cond_corporal)
                if 1.0 <= cc_val <= 5.0:
                    self.registrar_condicion_corporal(
                        animal_tag_or_id=vaca_id,
                        escala_1_5=cc_val,
                        fecha=f,
                        observador=responsable,
                        registrado_por=registrado_por,
                    )
            except Exception as e_cc:
                logger.warning("No se pudo registrar condición corporal asociada al diagnóstico: %s", e_cc)

        # Un positivo antes del día 50 del último servicio (la ecografía del
        # día 35) es provisional: cierra la alerta de ECOGRAFIA pero deja
        # pendiente la palpación de confirmación del día 60.
        provisional = False
        if res_norm == "PREÑADA":
            ult_serv = self.query_one(
                "SELECT fecha FROM servicios WHERE vaca_id = ? AND fecha <= ? ORDER BY fecha DESC LIMIT 1",
                (vaca_id, f),
            )
            f_serv = to_date(ult_serv["fecha"]) if ult_serv else None
            f_diag = to_date(f)
            provisional = bool(f_serv and f_diag and (f_diag - f_serv).days < 50)

        # Actualizar estado del servicio más reciente de la vaca
        if res_norm == "PREÑADA" and provisional:
            self.execute(
                """
                UPDATE alertas
                SET estado = 'CUMPLIDA', fecha_cumplida = ?
                WHERE animal_id = ? AND tipo_alerta = 'ECOGRAFIA' AND estado = 'PENDIENTE'
                """,
                (f, vaca_id),
            )
        elif res_norm == "PREÑADA":
            f_date = to_date(f)
            fep_diag = iso(add_days(f_date, 283 - dias_g)) if (dias_g and dias_g > 0 and f_date) else None
            if toro_pajuela:
                try:
                    self.execute(
                        """
                        UPDATE servicios
                        SET toro_pajilla = COALESCE(toro_pajilla, ?)
                        WHERE id = (
                            SELECT id FROM servicios
                            WHERE vaca_id = ? AND (fecha <= ? OR fecha IS NULL)
                            ORDER BY fecha DESC LIMIT 1
                        )
                        """,
                        (toro_pajuela.strip(), vaca_id, f),
                    )
                except Exception:
                    pass
            if fep_diag:
                self.execute(
                    """
                    UPDATE servicios
                    SET estado = 'CONFIRMADA', fep_calculada = ?
                    WHERE id = (
                        SELECT id FROM servicios
                        WHERE vaca_id = ? AND (fecha <= ? OR fecha IS NULL)
                        ORDER BY fecha DESC LIMIT 1
                    ) AND (estado IS NULL OR estado = 'SERVIDA' OR estado = 'PENDIENTE' OR estado = 'CONFIRMADA')
                    """,
                    (fep_diag, vaca_id, f),
                )
            else:
                self.execute(
                    """
                    UPDATE servicios
                    SET estado = 'CONFIRMADA'
                    WHERE id = (
                        SELECT id FROM servicios
                        WHERE vaca_id = ? AND (fecha <= ? OR fecha IS NULL)
                        ORDER BY fecha DESC LIMIT 1
                    ) AND (estado IS NULL OR estado = 'SERVIDA' OR estado = 'PENDIENTE')
                    """,
                    (vaca_id, f),
                )
            # Marcar alertas de palpación / ecografía pendientes como cumplidas
            self.execute(
                """
                UPDATE alertas
                SET estado = 'CUMPLIDA', fecha_cumplida = ?
                WHERE animal_id = ? AND tipo_alerta IN ('PALPACION', 'ECOGRAFIA') AND estado = 'PENDIENTE'
                """,
                (f, vaca_id),
            )
        elif res_norm == "VACIA":
            self.execute(
                """
                UPDATE servicios
                SET estado = 'FALLIDO', fep_calculada = NULL
                WHERE id = (
                    SELECT id FROM servicios
                    WHERE vaca_id = ? AND (fecha <= ? OR fecha IS NULL)
                    ORDER BY fecha DESC LIMIT 1
                ) AND (estado IS NULL OR estado = 'SERVIDA' OR estado = 'PENDIENTE' OR estado = 'CONFIRMADA')
                """,
                (vaca_id, f),
            )
            # Cancelar alertas asociadas a la preñez que queden pendientes
            self.execute(
                """
                UPDATE alertas
                SET estado = 'CANCELADA', fecha_cumplida = ?
                WHERE animal_id = ? AND tipo_alerta IN ('PARTO_ESPERADO', 'SECADO', 'PALPACION', 'ECOGRAFIA') AND estado = 'PENDIENTE'
                """,
                (f, vaca_id),
            )

        return diag_id

    def listar_diagnosticos(self, vaca_tag_or_id=None, limit: int = 50) -> list[sqlite3.Row]:
        if vaca_tag_or_id is not None:
            aid = self.resolve_animal(vaca_tag_or_id)
            if aid is None:
                return []
            return self.query(
                """
                SELECT d.*, a.tag, a.nombre
                FROM diagnosticos_gestacion d
                JOIN animales a ON a.id_animal = d.vaca_id
                WHERE d.vaca_id = ?
                ORDER BY d.fecha DESC, d.id DESC
                LIMIT ?
                """,
                (aid, limit),
            )
        return self.query(
            """
            SELECT d.*, a.tag, a.nombre
            FROM diagnosticos_gestacion d
            JOIN animales a ON a.id_animal = d.vaca_id
            ORDER BY d.fecha DESC, d.id DESC
            LIMIT ?
            """,
            (limit,),
        )

    def ultimo_diagnostico(self, vaca_tag_or_id) -> Optional[sqlite3.Row]:
        aid = self.resolve_animal(vaca_tag_or_id)
        if aid is None:
            return None
        return self.query_one(
            "SELECT * FROM diagnosticos_gestacion WHERE vaca_id = ? ORDER BY fecha DESC, id DESC LIMIT 1",
            (aid,),
        )

    # Estados de servicio que ya traen su resultado (los pone registrar_diagnostico).
    _ESTADOS_SERV_PRENADA = ("CONFIRMADA", "PREÑADA", "PRENADA", "PREÑADA_ECO", "PREÑADA_PALP")
    _ESTADOS_SERV_VACIA = ("FALLIDO", "VACIA", "VACÍA", "ABIERTA")
    # Dos servicios con menos de esto entre sí son el mismo celo (doble IA).
    _DIAS_MISMO_CELO = 3
    # Un parto en esta ventana después del servicio confirma que ese servicio preñó.
    _VENTANA_PARTO_DEL_SERVICIO = (255, 305)

    def resultados_servicios(self) -> list[dict]:
        """Resultado de cada servicio (todas las vacas, es historia):
        ``PRENADA`` / ``VACIA`` / ``None`` (todavía sin saber).

        - Si parió 255-305 días después (sin otro servicio en medio), ese servicio
          la preñó, aunque una palpación la haya dado vacía.
        - Si no, el estado del servicio (confirmado o fallido por palpación) manda.
        - Si la vaca se volvió a servir después sin parir en medio, ese servicio
          falló (repitió celo), aunque nadie la haya palpado vacía.
        - Si parió 255-305 días después, ese servicio la preñó.
        - Servicios del mismo celo (menos de 3 días entre sí) cuentan como uno.
        Cada palpación o eco NO suma una preñez: la preñez es del servicio."""
        servicios = self.query(
            "SELECT s.id, s.vaca_id, s.fecha, s.estado, s.toro_pajilla, s.inseminador FROM servicios s "
            "WHERE s.vaca_id IS NOT NULL AND s.fecha IS NOT NULL ORDER BY s.vaca_id, s.fecha, s.id"
        )
        partos = self.query(
            "SELECT vaca_id, fecha FROM partos WHERE vaca_id IS NOT NULL AND fecha IS NOT NULL "
            f"AND (id_cria IS NULL OR id_cria != vaca_id) AND {SQL_PARTO_REAL}"
        )
        partos_vaca: dict = {}
        for p in partos:
            d = to_date(p["fecha"])
            if d:
                partos_vaca.setdefault(p["vaca_id"], []).append(d)
        por_vaca: dict = {}
        for sv in servicios:
            d = to_date(sv["fecha"])
            if not d:
                continue
            lista = por_vaca.setdefault(sv["vaca_id"], [])
            estado = (sv["estado"] or "").upper()
            if lista and (d - lista[-1]["fecha_d"]).days < self._DIAS_MISMO_CELO:
                # Mismo celo: un solo servicio; se queda con el estado más informativo.
                if estado and not lista[-1]["estado"]:
                    lista[-1]["estado"] = estado
                if not lista[-1]["inseminador"]:
                    lista[-1]["inseminador"] = sv["inseminador"]
                continue
            lista.append({"id": sv["id"], "vaca_id": sv["vaca_id"], "fecha": iso(d), "fecha_d": d,
                          "estado": estado, "toro_pajilla": sv["toro_pajilla"],
                          "inseminador": sv["inseminador"]})
        lo, hi = self._VENTANA_PARTO_DEL_SERVICIO
        out: list[dict] = []
        for vid, lista in por_vaca.items():
            pv = sorted(partos_vaca.get(vid, []))
            for i, sv in enumerate(lista):
                d = sv["fecha_d"]
                sig = lista[i + 1]["fecha_d"] if i + 1 < len(lista) else None
                # El parto es de este servicio solo si no hubo otro servicio entre los dos.
                parto_ok = any(lo <= (p - d).days <= hi and (sig is None or sig >= p) for p in pv)
                # Un parto a tiempo manda sobre una palpación que la dio vacía
                # (el palpador se equivocó, no el servicio).
                if sv["estado"] in self._ESTADOS_SERV_PRENADA or parto_ok:
                    res = "PRENADA"
                elif sv["estado"] in self._ESTADOS_SERV_VACIA:
                    res = "VACIA"
                elif sig is not None and not any(d < p <= sig for p in pv):
                    res = "VACIA"  # repitió servicio sin parir en medio
                else:
                    res = None
                sv["resultado"] = res
                out.append(sv)
        return out

    def kpis_reproductivos_concepcion(self, toro_pajilla: Optional[str] = None,
                                      desde: Optional[str] = None) -> dict:
        """Tasa de Concepción (%) y Servicios por Concepción (S/C), contando
        cada servicio una vez con su resultado (``resultados_servicios``).

        Tasa = servicios que preñaron / servicios con resultado conocido.
        S/C = servicios con resultado conocido / servicios que preñaron
        (así S/C y tasa siempre cuadran: 50 % = 2,0). Los servicios recientes
        sin resultado todavía no cuentan en ninguno de los dos."""
        todos = self.resultados_servicios()
        if desde:
            todos = [r for r in todos if r["fecha"] >= str(desde)[:10]]

        def _resumen(lista: list[dict]) -> dict:
            pre = sum(1 for r in lista if r["resultado"] == "PRENADA")
            vac = sum(1 for r in lista if r["resultado"] == "VACIA")
            ev = pre + vac
            return {
                "servicios": len(lista), "evaluados": ev, "prenadas": pre, "vacias": vac,
                "tasa_concepcion": round(pre * 100.0 / ev, 1) if ev else 0.0,
                "sc": round(ev / pre, 2) if pre else None,
            }

        servicios = todos
        if toro_pajilla:
            t = toro_pajilla.strip().upper()
            servicios = [r for r in todos if t and t in (r["toro_pajilla"] or "").strip().upper()]
        g = _resumen(servicios)

        por_nombre: dict = {}
        for r in todos:
            nom = (r["toro_pajilla"] or "").strip()
            if nom:
                por_nombre.setdefault(nom.upper(), (nom, []))[1].append(r)
        por_toro = []
        for _clave, (nom, lista) in sorted(por_nombre.items()):
            rt = _resumen(lista)
            por_toro.append({"toro": nom, **rt})

        return {
            "total_servicios": g["servicios"],
            "total_evaluados": g["evaluados"],
            "total_prenadas": g["prenadas"],
            "total_vacias": g["vacias"],
            "tasa_concepcion": g["tasa_concepcion"],
            "servicios_por_concepcion": g["sc"],
            "por_toro": por_toro,
        }

    def dias_abiertos_concepcion(self, desde: Optional[str] = None,
                                 hoy: Optional[date] = None) -> Optional[dict]:
        """Días abiertos de verdad: del parto al servicio que la preñó, para
        cada preñez (``resultados_servicios``). Si se da ``desde``, solo las
        preñeces con servicio desde esa fecha. Se descartan valores fuera de
        20-600 días (casi siempre un parto que no se anotó)."""
        partos = self.query(
            "SELECT vaca_id, fecha FROM partos WHERE vaca_id IS NOT NULL AND fecha IS NOT NULL "
            f"AND (id_cria IS NULL OR id_cria != vaca_id) AND {SQL_PARTO_REAL}"
        )
        pv: dict = {}
        for p in partos:
            d = to_date(p["fecha"])
            if d:
                pv.setdefault(p["vaca_id"], []).append(d)
        valores = []
        for r in self.resultados_servicios():
            if r["resultado"] != "PRENADA" or (desde and r["fecha"] < str(desde)[:10]):
                continue
            previos = [p for p in pv.get(r["vaca_id"], []) if p < r["fecha_d"]]
            if not previos:
                continue  # novilla: no tiene días abiertos
            da = (r["fecha_d"] - max(previos)).days
            if 20 <= da <= 600:
                valores.append(da)
        if not valores:
            return None
        return {"dias_abiertos_promedio": round(sum(valores) / len(valores)), "n": len(valores)}

    def dias_abiertos_promedio_hato(self, hoy: Optional[date] = None) -> Optional[dict]:
        """Días abiertos promedio del hato: vacas ACTIVAS paridas cuyo último
        parto no tiene un servicio posterior registrado (siguen "abiertas"
        desde ese parto). Misma definición usada en el panel poblacional del
        bot (``formatear_poblacion_panel``) -- fuente única para que ambos
        coincidan."""
        hoy = hoy or date.today()
        vacas_paridas = self.query(
            """
            SELECT a.id_animal FROM partos p
            JOIN animales a ON a.id_animal = p.vaca_id
            WHERE a.estado = 'ACTIVO' AND p.fecha IS NOT NULL
              AND (p.id_cria IS NULL OR p.id_cria != a.id_animal)
            GROUP BY a.id_animal
            """
        )
        dias_lista = []
        for v in vacas_paridas:
            p_ult = self.ultimo_parto(v["id_animal"])
            if not (p_ult and p_ult["fecha"] and to_date(p_ult["fecha"])):
                continue
            f_parto = to_date(p_ult["fecha"])
            s_ult = self.ultimo_servicio(v["id_animal"])
            if s_ult and s_ult["fecha"] and to_date(s_ult["fecha"]) and to_date(s_ult["fecha"]) >= f_parto:
                continue
            dias_lista.append((hoy - f_parto).days)
        if not dias_lista:
            return None
        return {
            "dias_abiertos_promedio": round(sum(dias_lista) / len(dias_lista)),
            "n": len(dias_lista),
        }

    def intervalos_entre_partos(self) -> list[int]:
        """Días entre partos consecutivos de cada vaca (todas, también las ya
        vendidas o muertas: es historia). Solo cuentan partos de verdad: un
        aborto o reabsorción no es un parto, así que no parte el intervalo en
        dos (parto -> aborto -> parto es UN intervalo, del primero al último
        parto). Gemelos (2 filas el mismo día) cuentan una vez."""
        return [i["dias"] for i in self.intervalos_entre_partos_detalle()]

    def intervalos_entre_partos_detalle(self) -> list[dict]:
        """Lo mismo que ``intervalos_entre_partos`` pero con la vaca y las dos
        fechas de parto: [{vaca_id, dias, desde, hasta}]."""
        filas = self.query(
            "SELECT vaca_id, fecha FROM partos WHERE vaca_id IS NOT NULL AND fecha IS NOT NULL "
            "AND (id_cria IS NULL OR id_cria != vaca_id) "
            f"AND {SQL_PARTO_REAL} ORDER BY vaca_id, fecha"
        )
        por_vaca: dict = {}
        for f in filas:
            d = to_date(f["fecha"])
            if d:
                por_vaca.setdefault(f["vaca_id"], []).append(d)
        out: list[dict] = []
        for vaca_id, fechas in por_vaca.items():
            for i in range(1, len(fechas)):
                dias = (fechas[i] - fechas[i - 1]).days
                if dias > 0:
                    out.append({"vaca_id": vaca_id, "dias": dias,
                                "desde": fechas[i - 1].isoformat(),
                                "hasta": fechas[i].isoformat()})
        return out

    def iep_promedio_hato(self, umbral_max_dias: Optional[int] = 730) -> Optional[dict]:
        """IEP (Intervalo Entre Partos) promedio del hato: para cada vaca con
        2+ partos registrados, promedia la diferencia en días entre partos
        consecutivos (el primer parto de cada vaca no tiene intervalo previo,
        así que no cuenta). Misma fuente e igual filtro por defecto que
        ``engine.charts.generar_grafico_iep_boxplot`` (excluye intervalos
        >730 días -- casi siempre huecos de registro, no gestaciones reales)
        para que el número acá y el boxplot coincidan."""
        intervalos = [
            d for d in self.intervalos_entre_partos()
            if umbral_max_dias is None or d <= umbral_max_dias
        ]
        if not intervalos:
            return None
        return {
            "iep_promedio_dias": round(sum(intervalos) / len(intervalos)),
            "n_intervalos": len(intervalos),
        }

    def edad_primer_parto_promedio_meses(self) -> Optional[dict]:
        """Edad promedio (meses) al primer parto, para vacas con fecha de
        nacimiento conocida y al menos un parto registrado. Descarta edades
        fuera de 12-120 meses (1-10 años) por ser evidentemente fechas mal
        cargadas, no primeros partos reales."""
        vacas = self.query(
            "SELECT DISTINCT vaca_id FROM partos WHERE vaca_id IS NOT NULL AND fecha IS NOT NULL"
        )
        dias_validos = []
        for v in vacas:
            vid = v["vaca_id"]
            a = self.query_one("SELECT fecha_nacimiento FROM animales WHERE id_animal = ?", (vid,))
            fnac = to_date(a["fecha_nacimiento"]) if a else None
            if not fnac:
                continue
            primer = self.query_one(
                "SELECT fecha FROM partos WHERE vaca_id = ? AND fecha IS NOT NULL ORDER BY fecha ASC LIMIT 1",
                (vid,),
            )
            fp = to_date(primer["fecha"]) if primer else None
            if not fp or fp <= fnac:
                continue
            dias = (fp - fnac).days
            if 365 <= dias <= 3650:
                dias_validos.append(dias)
        if not dias_validos:
            return None
        meses = sum(dias_validos) / len(dias_validos) / 30.44
        return {"edad_primer_parto_meses": round(meses, 1), "n": len(dias_validos)}

    # ------------------------------------------------------------------ #
    # Termo Criogénico y Pajuelas (Fase 5.1)
    # ------------------------------------------------------------------ #
    def registrar_pajuela(self, codigo_toro: str, raza: Optional[str] = None,
                          procedencia: Optional[str] = None, canastilla: Optional[str] = None,
                          cantidad: int = 1, costo: float = 0.0, fecha_ingreso: Optional[str] = None) -> int:
        toro_clean = str(codigo_toro).strip()
        if not toro_clean:
            raise ValueError("Código de toro requerido")
        canastilla_clean = str(canastilla).strip() if canastilla else None
        f_ing = iso(fecha_ingreso) or date.today().isoformat()
        cant = int(cantidad)

        if canastilla_clean:
            fila = self.query_one(
                "SELECT id, cantidad FROM pajuelas_inventario WHERE UPPER(codigo_toro) = UPPER(?) AND UPPER(canastilla) = UPPER(?) LIMIT 1",
                (toro_clean, canastilla_clean),
            )
        else:
            fila = self.query_one(
                "SELECT id, cantidad FROM pajuelas_inventario WHERE UPPER(codigo_toro) = UPPER(?) LIMIT 1",
                (toro_clean,),
            )

        if fila:
            pid = fila["id"]
            self.execute(
                """
                UPDATE pajuelas_inventario
                SET cantidad = cantidad + ?,
                    raza = COALESCE(?, raza),
                    procedencia = COALESCE(?, procedencia),
                    canastilla = COALESCE(?, canastilla),
                    costo = CASE WHEN ? > 0 THEN ? ELSE costo END,
                    estado = 'ACTIVO'
                WHERE id = ?
                """,
                (cant, raza, procedencia, canastilla_clean, float(costo), float(costo), pid),
            )
            return pid

        return self.insert("pajuelas_inventario", dict(
            codigo_toro=toro_clean,
            raza=raza,
            procedencia=procedencia,
            canastilla=canastilla_clean,
            cantidad=cant,
            costo=float(costo),
            fecha_ingreso=f_ing,
            estado="ACTIVO",
            creado_en=self._ahora(),
        ))

    registrar_pajilla = registrar_pajuela

    def descontar_pajuela(self, codigo_toro: str, cantidad: int = 1) -> bool:
        if not codigo_toro:
            return False
        toro_clean = str(codigo_toro).strip()
        cant = int(cantidad)
        fila = self.query_one(
            "SELECT id, cantidad FROM pajuelas_inventario WHERE (UPPER(codigo_toro) = UPPER(?) OR codigo_toro LIKE ?) AND cantidad >= ? ORDER BY id ASC LIMIT 1",
            (toro_clean, f"%{toro_clean}%", cant),
        )
        if fila:
            self.execute(
                "UPDATE pajuelas_inventario SET cantidad = cantidad - ? WHERE id = ?",
                (cant, fila["id"]),
            )
            return True
        return False

    descontar_pajilla = descontar_pajuela

    def listar_pajuelas(self, solo_activas: bool = True) -> list[sqlite3.Row]:
        if solo_activas:
            return self.query("SELECT * FROM pajuelas_inventario WHERE COALESCE(estado, 'ACTIVO') = 'ACTIVO' ORDER BY COALESCE(canastilla, 'ZZ'), codigo_toro ASC")
        return self.query("SELECT * FROM pajuelas_inventario ORDER BY COALESCE(canastilla, 'ZZ'), codigo_toro ASC")

    def listar_pajuelas_inactivas(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM pajuelas_inventario WHERE COALESCE(estado, 'ACTIVO') != 'ACTIVO' ORDER BY COALESCE(canastilla, 'ZZ'), codigo_toro ASC")

    listar_pajillas = listar_pajuelas
    listar_pajillas_inactivas = listar_pajuelas_inactivas

    def obtener_pajuela(self, codigo_toro: str) -> Optional[sqlite3.Row]:
        t = str(codigo_toro).strip()
        return self.query_one(
            "SELECT * FROM pajuelas_inventario WHERE UPPER(codigo_toro) = UPPER(?) OR codigo_toro LIKE ? LIMIT 1",
            (t, f"%{t}%"),
        )

    obtener_pajilla = obtener_pajuela

    def alertas_stock_pajuelas(self, umbral_critico: int = 2) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM pajuelas_inventario WHERE COALESCE(estado, 'ACTIVO') = 'ACTIVO' AND cantidad <= ? ORDER BY cantidad ASC, codigo_toro ASC",
            (umbral_critico,),
        )

    alertas_stock_pajillas = alertas_stock_pajuelas

    def actualizar_estado_pajuela(self, id_o_codigo, nuevo_estado: str) -> bool:
        est = "INACTIVO" if str(nuevo_estado).strip().upper() in ("INACTIVO", "INACTIVA", "AGOTADO", "AGOTADA", "USADA", "USADO") else "ACTIVO"
        try:
            val_id = int(id_o_codigo)
            self.execute("UPDATE pajuelas_inventario SET estado = ? WHERE id = ?", (est, val_id))
            return True
        except (ValueError, TypeError):
            self.execute("UPDATE pajuelas_inventario SET estado = ? WHERE UPPER(codigo_toro) = UPPER(?)", (est, str(id_o_codigo).strip()))
            return True

    actualizar_estado_pajilla = actualizar_estado_pajuela

    def registrar_recarga_nitrogeno(self, fecha_recarga=None, dias_intervalo: int = 21, proxima_recarga=None) -> int:
        f_rec = iso(fecha_recarga) or date.today().isoformat()
        intervalo = int(dias_intervalo) if dias_intervalo else 21
        if proxima_recarga:
            prox = iso(proxima_recarga)
        else:
            prox = iso(add_days(f_rec, intervalo))

        recarga_id = self.insert("termo_nitrogeno", dict(
            fecha_recarga=f_rec,
            proxima_recarga=prox,
            dias_intervalo=intervalo,
            creado_en=self._ahora(),
        ))

        self.execute(
            "UPDATE alertas SET estado = 'CUMPLIDA', fecha_cumplida = ? WHERE tipo_alerta = 'RECARGA_NITROGENO' AND estado = 'PENDIENTE'",
            (f_rec,),
        )
        self.insert("alertas", dict(
            animal_id=None,
            tipo_alerta="RECARGA_NITROGENO",
            fecha_programada=prox,
            estado="PENDIENTE",
            descripcion=f"Recarga periódica de nitrógeno líquido para termo ({intervalo} días)",
        ))

        return recarga_id

    def ultimo_estado_termo(self, hoy=None) -> Optional[dict]:
        fecha_ref = to_date(hoy) or date.today()
        row = self.query_one("SELECT * FROM termo_nitrogeno ORDER BY fecha_recarga DESC, id DESC LIMIT 1")
        if not row:
            return None
        f_rec = to_date(row["fecha_recarga"])
        prox = to_date(row["proxima_recarga"]) or (add_days(f_rec, row["dias_intervalo"]) if f_rec else None)
        dias_desde = (fecha_ref - f_rec).days if f_rec else 0
        dias_restantes = (prox - fecha_ref).days if prox else 0
        alerta_critica = dias_restantes <= 3

        return {
            "id": row["id"],
            "fecha_recarga": row["fecha_recarga"],
            "proxima_recarga": iso(prox),
            "dias_intervalo": row["dias_intervalo"],
            "dias_desde_recarga": dias_desde,
            "dias_restantes": dias_restantes,
            "alerta_critica": alerta_critica,
        }

    def listar_recargas_nitrogeno(self, limit: int = 10) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM termo_nitrogeno ORDER BY fecha_recarga DESC, id DESC LIMIT ?", (limit,))

    def _son_gemelos_registrados(self, id_animales: list[int]) -> bool:
        """True si todos los animales dados son crías de partos con
        tipo_evento='GEMELAR' que comparten el mismo grupo_parto_id."""
        if not id_animales:
            return False
        filas = self.query(
            f"SELECT id_cria, tipo_evento, grupo_parto_id FROM partos "
            f"WHERE id_cria IN ({','.join('?' * len(id_animales))})",
            tuple(id_animales),
        )
        por_cria = {f["id_cria"]: f for f in filas}
        if not all(aid in por_cria for aid in id_animales):
            return False
        grupos = {por_cria[aid]["grupo_parto_id"] for aid in id_animales}
        tipos = {(por_cria[aid]["tipo_evento"] or "").upper() for aid in id_animales}
        return tipos == {"GEMELAR"} and len(grupos) == 1 and None not in grupos

    def detectar_duplicados_geneticos(self) -> list[dict]:
        """Agrupa animales ACTIVOS por (madre_id, padre_id, fecha_nacimiento) y
        devuelve los grupos con más de un animal: casi siempre el mismo
        nacimiento importado dos veces bajo tags distintos (ej. 'N065' vs
        'NO65', confusión letra O / dígito 0 al transcribir o en el DBF).
        Requiere madre_id y fecha_nacimiento no nulos para evitar falsos
        positivos entre animales sin genealogía registrada. Excluye grupos
        donde TODOS los animales están vinculados a un parto con
        tipo_evento='GEMELAR' (registro estructurado) o, para datos legacy
        importados antes de ese campo, tienen en sus notas una marca de
        mellizos (ej. 'GEMELA1'/'GEMELA2'): un parto doble real no es un
        duplicado."""
        grupos_raw = self.query(
            """
            SELECT madre_id, padre_id, fecha_nacimiento, COUNT(*) AS n
            FROM animales
            WHERE estado = 'ACTIVO' AND madre_id IS NOT NULL AND fecha_nacimiento IS NOT NULL
            GROUP BY madre_id, padre_id, fecha_nacimiento
            HAVING COUNT(*) > 1
            ORDER BY fecha_nacimiento DESC
            """
        )
        patron_mellizos = re.compile(r"gemel|melliz", re.IGNORECASE)
        grupos = []
        for g in grupos_raw:
            animales = self.query(
                "SELECT id_animal, tag, notas FROM animales "
                "WHERE estado = 'ACTIVO' AND madre_id = ? "
                "AND (padre_id IS ? ) AND fecha_nacimiento = ?",
                (g["madre_id"], g["padre_id"], g["fecha_nacimiento"]),
            )
            if animales and self._son_gemelos_registrados([a["id_animal"] for a in animales]):
                continue  # parto múltiple real (mellizos), no un duplicado
            if animales and all(a["notas"] and patron_mellizos.search(a["notas"]) for a in animales):
                continue  # parto múltiple real (mellizos legacy en notas), no un duplicado
            madre = self.get_animal(g["madre_id"])
            grupos.append({
                "madre_id": g["madre_id"],
                "madre_tag": madre["tag"] if madre else str(g["madre_id"]),
                "fecha_nacimiento": g["fecha_nacimiento"],
                "ids": [a["id_animal"] for a in animales],
                "tags": [a["tag"] for a in animales],
                "n": g["n"],
            })
        return grupos

    def ultimas_notas_campo(self, limite: int = 15) -> list[dict]:
        """Recupera las últimas notas u observaciones de campo no vacías de todas las tablas."""
        filas = self.query(
            """
            SELECT * FROM (
                SELECT 'Ficha Animal' AS tipo, a.tag AS tag, a.fecha_nacimiento AS fecha, a.notas AS nota, a.id_animal AS id
                FROM animales a WHERE a.notas IS NOT NULL AND TRIM(a.notas) != ''
                UNION ALL
                SELECT 'Parto' AS tipo, a.tag AS tag, p.fecha AS fecha, p.notas AS nota, p.id AS id
                FROM partos p LEFT JOIN animales a ON a.id_animal = p.vaca_id
                WHERE p.notas IS NOT NULL AND TRIM(p.notas) != ''
                UNION ALL
                SELECT 'Muerte' AS tipo, a.tag AS tag, m.fecha AS fecha, COALESCE(m.notas, m.causa_presunta) AS nota, m.id AS id
                FROM muertes m LEFT JOIN animales a ON a.id_animal = m.animal_id
                WHERE (m.notas IS NOT NULL AND TRIM(m.notas) != '') OR (m.causa_presunta IS NOT NULL AND TRIM(m.causa_presunta) != '')
                UNION ALL
                SELECT 'Celo' AS tipo, a.tag AS tag, c.fecha AS fecha, c.notas AS nota, c.id AS id
                FROM celos c LEFT JOIN animales a ON a.id_animal = c.vaca_id
                WHERE c.notas IS NOT NULL AND TRIM(c.notas) != ''
                UNION ALL
                SELECT 'Tratamiento' AS tipo, a.tag AS tag, t.fecha AS fecha, t.diagnostico AS nota, t.id AS id
                FROM tratamientos t LEFT JOIN animales a ON a.id_animal = t.animal_id
                WHERE t.diagnostico IS NOT NULL AND TRIM(t.diagnostico) != ''
                UNION ALL
                SELECT 'Movimiento' AS tipo, a.tag AS tag, mo.fecha AS fecha, mo.notas AS nota, mo.id AS id
                FROM movimientos mo LEFT JOIN animales a ON a.id_animal = mo.animal_id
                WHERE mo.notas IS NOT NULL AND TRIM(mo.notas) != ''
                UNION ALL
                SELECT 'Leche' AS tipo, a.tag AS tag, pl.fecha AS fecha, pl.notas AS nota, pl.id AS id
                FROM produccion_leche pl LEFT JOIN animales a ON a.id_animal = pl.animal_id
                WHERE pl.notas IS NOT NULL AND TRIM(pl.notas) != ''
                UNION ALL
                SELECT 'Foto' AS tipo, COALESCE(f.tag, a.tag) AS tag, f.fecha AS fecha, COALESCE(f.caption, f.notas) AS nota, f.id AS id
                FROM fotos f LEFT JOIN animales a ON a.id_animal = f.animal_id
                WHERE (f.caption IS NOT NULL AND TRIM(f.caption) != '') OR (f.notas IS NOT NULL AND TRIM(f.notas) != '')
            )
            ORDER BY fecha DESC, id DESC
            LIMIT ?
            """,
            (limite,),
        )
        return [dict(f) for f in filas]

    def ultimos_registros(self, limite: int = 15) -> list[sqlite3.Row]:
        """Últimos eventos registrados en cualquiera de las tablas de
        TABLAS_EVENTOS, ordenados por momento de inserción (no por fecha del
        evento). Usado por /ultimos y /deshacer para que un admin pueda ver
        y corregir un registro reciente hecho por error (propio o de un
        trabajador). Los registros creados antes de esta migración no tienen
        creado_en y quedan al final."""
        return self.query(
            """
            SELECT * FROM (
                SELECT 'partos' AS tabla, p.id AS id, a.tag AS tag, p.fecha AS fecha,
                       ('Parto' || CASE WHEN p.sexo_cria IS NOT NULL THEN ' - cría ' || p.sexo_cria ELSE '' END) AS resumen,
                       p.creado_en AS creado_en, p.registrado_por AS registrado_por
                FROM partos p LEFT JOIN animales a ON a.id_animal = p.vaca_id
                UNION ALL
                SELECT 'muertes', m.id, a.tag, m.fecha,
                       ('Muerte' || CASE WHEN m.causa_presunta IS NOT NULL THEN ' - ' || m.causa_presunta ELSE '' END),
                       m.creado_en, m.registrado_por
                FROM muertes m LEFT JOIN animales a ON a.id_animal = m.animal_id
                UNION ALL
                SELECT 'servicios', s.id, a.tag, s.fecha,
                       ('Servicio ' || COALESCE(s.tipo_servicio, '')),
                       s.creado_en, s.registrado_por
                FROM servicios s LEFT JOIN animales a ON a.id_animal = s.vaca_id
                UNION ALL
                SELECT 'celos', c.id, a.tag, c.fecha,
                       ('Celo ' || COALESCE(c.am_pm, '')),
                       c.creado_en, c.registrado_por
                FROM celos c LEFT JOIN animales a ON a.id_animal = c.vaca_id
                UNION ALL
                SELECT 'tratamientos', t.id, a.tag, t.fecha,
                       ('Tratamiento' || CASE WHEN t.producto IS NOT NULL THEN ' - ' || t.producto ELSE '' END),
                       t.creado_en, t.registrado_por
                FROM tratamientos t LEFT JOIN animales a ON a.id_animal = t.animal_id
                UNION ALL
                SELECT 'traslados', tr.id, a.tag, tr.fecha,
                       'Traslado',
                       tr.creado_en, tr.registrado_por
                FROM traslados tr LEFT JOIN animales a ON a.id_animal = tr.animal_id
                UNION ALL
                SELECT 'destetes', de.id, a.tag, de.fecha,
                       ('Destete' || CASE WHEN de.peso_kg IS NOT NULL THEN ' - ' || de.peso_kg || 'kg' ELSE '' END),
                       de.creado_en, de.registrado_por
                FROM destetes de LEFT JOIN animales a ON a.id_animal = de.animal_id
                UNION ALL
                SELECT 'pesajes', pe.id, a.tag, pe.fecha,
                       ('Pesaje' || CASE WHEN pe.peso_kg IS NOT NULL THEN ' ' || pe.peso_kg || 'kg' ELSE '' END),
                       pe.creado_en, pe.registrado_por
                FROM pesajes pe LEFT JOIN animales a ON a.id_animal = pe.animal_id
                UNION ALL
                SELECT 'movimientos', mo.id, a.tag, mo.fecha,
                       ('Movimiento ' || COALESCE(mo.tipo_movimiento, '')),
                       mo.creado_en, mo.registrado_por
                FROM movimientos mo LEFT JOIN animales a ON a.id_animal = mo.animal_id
                UNION ALL
                SELECT 'condicion_corporal', cc.id, a.tag, cc.fecha,
                       ('Condición corporal' || CASE WHEN cc.valor IS NOT NULL THEN ' ' || cc.valor ELSE '' END),
                       cc.creado_en, cc.registrado_por
                FROM condicion_corporal cc LEFT JOIN animales a ON a.id_animal = cc.animal_id
                UNION ALL
                SELECT 'produccion_leche', pl.id, a.tag, pl.fecha,
                       ('Leche' || CASE WHEN pl.litros IS NOT NULL THEN ' ' || pl.litros || 'L' ELSE '' END),
                       pl.creado_en, pl.registrado_por
                FROM produccion_leche pl LEFT JOIN animales a ON a.id_animal = pl.animal_id
                UNION ALL
                SELECT 'diagnosticos_gestacion', dg.id, a.tag, dg.fecha,
                       ('Diagnóstico gestación: ' || COALESCE(dg.resultado, 'PREÑADA') || CASE WHEN dg.dias_gestacion IS NOT NULL THEN ' (' || dg.dias_gestacion || 'd)' ELSE '' END),
                       dg.creado_en, dg.registrado_por
                FROM diagnosticos_gestacion dg LEFT JOIN animales a ON a.id_animal = dg.vaca_id
            )
            ORDER BY creado_en IS NULL, creado_en DESC, id DESC
            LIMIT ?
            """,
            (limite,),
        )

    ultimos_registros_creados = ultimos_registros

    def detalle_registro(self, tabla: str, id_registro: int) -> Optional[dict]:
        """Detalle legible de una fila puntual de una tabla de eventos, para
        que /deshacer muestre qué se va a borrar antes de confirmar."""
        if tabla not in self.TABLAS_EVENTOS:
            return None
        fk_animal = "vaca_id" if tabla in ("partos", "servicios", "celos", "diagnosticos_gestacion") else ("animal_id" if tabla not in ("pluviometria", "aforos_historico", "monitoreo_satelital_ndvi", "monitoreo_satelital_lluvia") else None)
        fila = self.query_one(f"SELECT * FROM {tabla} WHERE id = ?", (id_registro,))
        if fila is None:
            return None
        animal = self.get_animal(fila[fk_animal]) if fk_animal and fila[fk_animal] is not None else None
        tag = animal["tag"] if animal else ("-" if tabla in ("pluviometria", "aforos_historico", "monitoreo_satelital_ndvi", "monitoreo_satelital_lluvia") else "?")
        resumenes = {
            "partos": lambda f: f"Parto de {tag} — cría {f['sexo_cria'] or '?'}",
            "muertes": lambda f: f"Muerte de {tag}" + (f" — {f['causa_presunta']}" if f["causa_presunta"] else ""),
            "servicios": lambda f: f"Servicio de {tag} ({f['tipo_servicio'] or '?'})",
            "celos": lambda f: f"Celo de {tag} ({f['am_pm'] or '?'})",
            "tratamientos": lambda f: f"Tratamiento de {tag}" + (f" — {f['producto']}" if f["producto"] else ""),
            "traslados": lambda f: f"Traslado de {tag} (lote {f['lote'] or '?'})",
            "destetes": lambda f: f"Destete de {tag}" + (f" — {f['peso_kg']}kg" if f["peso_kg"] is not None else ""),
            "pesajes": lambda f: f"Pesaje de {tag}" + (f" — {f['peso_kg']}kg" if f["peso_kg"] is not None else ""),
            "movimientos": lambda f: f"Movimiento de {tag} ({f['tipo_movimiento'] or '?'})",
            "condicion_corporal": lambda f: f"Condición corporal de {tag}" + (f" — {f['valor']}" if f["valor"] is not None else ""),
            "produccion_leche": lambda f: f"Producción de leche de {tag}" + (f" — {f['litros']}L" if f["litros"] is not None else ""),
            "diagnosticos_gestacion": lambda f: f"Diagnóstico de gestación de {tag}: {f['resultado'] or '?'}" + (f" ({f['dias_gestacion']}d)" if f["dias_gestacion"] else ""),
            "pluviometria": lambda f: f"Pluviometría: {f['mm_lluvia']}mm" + (f" ({f['estacion_o_sector']})" if f["estacion_o_sector"] else ""),
            "aforos_historico": lambda f: f"Aforo potrero #{f['potrero_id']}: {f['aforo_kg_m2']} kg/m²",
            "monitoreo_satelital_ndvi": lambda f: f"Lectura satelital potrero #{f['potrero_id']}: NDVI {f['ndvi_promedio']}",
            "monitoreo_satelital_lluvia": lambda f: f"Lluvia satelital estimada: {f['mm_estimado']}mm ({f['dias_acumulados']}d, {f['fuente']})",
        }
        return {
            "tabla": tabla, "id": id_registro, "tag": tag,
            "fecha": fila["fecha"], "resumen": resumenes[tabla](fila),
            "creado_en": fila["creado_en"], "registrado_por": fila["registrado_por"],
        }

    def eliminar_registro(self, tabla: str, id_registro: int) -> bool:
        """Elimina una fila puntual de una tabla de eventos por id (comando
        /deshacer). Restringido a TABLAS_EVENTOS por allow-list. Reutiliza
        eliminar_evento para revertir estados colaterales (muerte -> ACTIVO,
        traslado -> potrero anterior, etc.)."""
        if tabla not in self.TABLAS_EVENTOS:
            raise ValueError(f"Tabla no permitida para /deshacer: {tabla}")
        res = self.eliminar_evento(tipo=tabla, eid=id_registro)
        if res.get("ok"):
            return True
        # Si no fue manejado por ramas específicas, fallback de borrado seguro en la tabla
        cur = self.conn.execute(f"DELETE FROM {tabla} WHERE id = ?", (id_registro,))
        self.conn.commit()
        return cur.rowcount > 0

    def ultimos_pesajes(self, animal_tag_or_id, n: int = 2) -> list[sqlite3.Row]:
        aid = self.resolve_animal(animal_tag_or_id)
        if aid is None:
            return []
        return self.query(
            "SELECT * FROM pesajes WHERE animal_id = ? ORDER BY fecha DESC LIMIT ?", (aid, n)
        )

    def historial(self, animal_tag_or_id) -> dict[str, list[sqlite3.Row]]:
        aid = self.resolve_animal(animal_tag_or_id)
        if aid is None:
            return {}
        animal = self.get_animal(aid)
        tag = animal["tag"] if animal else str(aid)
        es_macho = bool(animal and (animal["sexo"] or "").strip().lower().startswith("m"))

        partos_propios = [] if es_macho else self.query(
            "SELECT * FROM partos WHERE vaca_id = ? AND (id_cria IS NULL OR id_cria != ?) ORDER BY fecha", (aid, aid)
        )
        servicios = [] if es_macho else self.query(
            "SELECT * FROM servicios WHERE vaca_id = ? ORDER BY fecha", (aid,)
        )
        celos = [] if es_macho else self.query(
            "SELECT * FROM celos WHERE vaca_id = ? ORDER BY fecha", (aid,)
        )
        diagnosticos = [] if es_macho else self.query(
            "SELECT * FROM diagnosticos_gestacion WHERE vaca_id = ? ORDER BY fecha ASC, id ASC", (aid,)
        )
        return {
            "partos": partos_propios,
            "nacimiento": self.query("SELECT * FROM partos WHERE id_cria = ? ORDER BY fecha", (aid,)),
            "servicios": servicios,
            "celos": celos,
            "diagnosticos": diagnosticos,
            "muertes": self.query("SELECT * FROM muertes WHERE animal_id = ? ORDER BY fecha", (aid,)),
            "tratamientos": self.query("SELECT * FROM tratamientos WHERE animal_id = ? ORDER BY fecha", (aid,)),
            "traslados": self.query("SELECT * FROM traslados WHERE animal_id = ? ORDER BY fecha", (aid,)),
            "destetes": self.query("SELECT * FROM destetes WHERE animal_id = ? ORDER BY fecha", (aid,)),
            "destetes_crias": [] if es_macho else self.query(
                "SELECT * FROM destetes WHERE madre_id = ? ORDER BY fecha", (aid,)
            ),
            "pesajes": self.query("SELECT * FROM pesajes WHERE animal_id = ? ORDER BY fecha", (aid,)),
            "movimientos": self.query("SELECT * FROM movimientos WHERE animal_id = ? ORDER BY fecha", (aid,)),
            "condicion_corporal": self.query(
                "SELECT * FROM condicion_corporal WHERE animal_id = ? ORDER BY fecha", (aid,)
            ),
            "produccion_leche": self.query(
                "SELECT * FROM produccion_leche WHERE animal_id = ? ORDER BY fecha", (aid,)
            ),
            "fotos": self.query("SELECT * FROM fotos WHERE animal_id = ? OR tag = ? ORDER BY fecha", (aid, tag)),
        }

    # ------------------------------------------------------------------ #
    # Genealogía y consanguinidad (skill ``@trazabilidad-ganadera``)
    # ------------------------------------------------------------------ #
    def _ancestros(self, animal_id: Optional[int], generaciones: int = 3) -> set[int]:
        """IDs de ancestros (madre/padre) hasta ``generaciones`` niveles."""
        vistos: set[int] = set()
        if animal_id is None:
            return vistos
        frontera = {animal_id}
        for _ in range(generaciones):
            nuevos: set[int] = set()
            for aid in frontera:
                row = self.query_one(
                    "SELECT madre_id, padre_id FROM animales WHERE id_animal = ?", (aid,)
                )
                if row is None:
                    continue
                for pid in (row["madre_id"], row["padre_id"]):
                    if pid is not None and pid != aid and pid not in vistos:
                        vistos.add(pid)
                        nuevos.add(pid)
            frontera = nuevos
        return vistos

    def parientes_3_generaciones(self, animal_tag_or_id) -> set[int]:
        """Devuelve los ancestros del animal en 3 generaciones (sin incluirlo)."""
        aid = self.resolve_animal(animal_tag_or_id)
        return self._ancestros(aid, 3)

    def verificar_consanguinidad(self, animal_id_hembra, toro_id) -> bool:
        """True si hembra y toro comparten ancestro en 3 generaciones (cruzamiento
        consanguíneo) o si uno es ancestro directo del otro."""
        ha = self.resolve_animal(animal_id_hembra)
        ta = self.resolve_animal(toro_id)
        if ha is None or ta is None:
            return False
        ancestros_h = self._ancestros(ha, 3)
        ancestros_t = self._ancestros(ta, 3)
        return bool(ancestros_h & ancestros_t) or ta in ancestros_h or ha in ancestros_t

    def _ancestros_nivel(self, animal_id: Optional[int], generaciones: int = 3) -> dict[int, int]:
        """Ancestro -> nivel mínimo (1=padres, 2=abuelos, 3=bisabuelos)."""
        niveles: dict[int, int] = {}
        if animal_id is None:
            return niveles
        frontera = {animal_id}
        for nivel in range(1, generaciones + 1):
            nuevos: set[int] = set()
            for aid in frontera:
                row = self.query_one(
                    "SELECT madre_id, padre_id FROM animales WHERE id_animal = ?", (aid,)
                )
                if row is None:
                    continue
                for pid in (row["madre_id"], row["padre_id"]):
                    if pid is not None and pid != aid and pid not in niveles:
                        niveles[pid] = nivel
                        nuevos.add(pid)
            frontera = nuevos
        return niveles

    @staticmethod
    def _etiqueta_parentesco(nivel: int, sexo: Optional[str]) -> str:
        sx = str(sexo or "").strip().lower()
        es_macho = sx.startswith("m")
        if nivel <= 1:
            return "padre" if es_macho else "madre"
        if nivel == 2:
            return "abuelo" if es_macho else "abuela"
        return "bisabuelo" if es_macho else "bisabuela"

    def simular_cruzamiento(self, vaca_tag, toro_tag) -> dict:
        """Simulador de cruzamiento en 1 toque (Fase 5.2): evalúa ANTES de
        servir si la vaca y el toro comparten familia en 3 generaciones.

        Solo lectura: nunca crea animales (un typo no genera fantasmas).
        Criterio idéntico a ``verificar_consanguinidad``: cualquier ancestro
        común en 3G o relación directa => NO RECOMENDADO.
        """
        vaca_t = str(vaca_tag or "").strip()
        toro_t = str(toro_tag or "").strip()
        no_eval = lambda motivo: {
            "evaluable": False, "apto": False, "veredicto": "NO EVALUABLE",
            "relacion_directa": None, "ancestros_comunes": [],
            "padres_conocidos_vaca": 0, "padres_conocidos_toro": 0,
            "pedigree_completo": False, "advertencia": None, "detalle": motivo,
        }
        if not vaca_t or not toro_t:
            return no_eval("Faltan la vaca o el toro para simular.")
        vaca_id = self.animal_id(vaca_t)
        toro_id = self.animal_id(toro_t)
        if vaca_id is None:
            return no_eval(f"La vaca '{vaca_t}' no está registrada.")
        if toro_id is None:
            return no_eval(
                f"El toro '{toro_t}' no está registrado en el hato "
                "(pajuela comercial o toro externo: sin pedigrí que comparar)."
            )
        if vaca_id == toro_id:
            return no_eval("La vaca y el toro son el mismo animal.")

        niv_vaca = self._ancestros_nivel(vaca_id, 3)
        niv_toro = self._ancestros_nivel(toro_id, 3)
        padres_vaca = sum(1 for _id, nv in niv_vaca.items() if nv == 1)
        padres_toro = sum(1 for _id, nv in niv_toro.items() if nv == 1)
        if not niv_vaca and not niv_toro:
            return no_eval(
                "Ninguno de los dos tiene padres registrados: "
                "no hay pedigrí que comparar."
            )

        def _ficha(aid: int) -> dict:
            row = self.query_one(
                "SELECT tag, nombre, sexo FROM animales WHERE id_animal = ?", (aid,)
            )
            if row is None:
                return {"tag": str(aid), "nombre": ""}
            return {"tag": row["tag"], "nombre": row["nombre"] or ""}

        # Relación directa (padre-hija, madre-hijo o el toro dentro del
        # árbol de la vaca y viceversa).
        relacion = None
        if toro_id in niv_vaca:
            fila_toro = self.query_one("SELECT sexo FROM animales WHERE id_animal = ?", (toro_id,))
            relacion = (
                f"el toro '{toro_t}' es "
                f"{self._etiqueta_parentesco(niv_vaca[toro_id], fila_toro['sexo'] if fila_toro else None)} "
                f"de la vaca '{vaca_t}'"
            )
        elif vaca_id in niv_toro:
            relacion = f"la vaca '{vaca_t}' es ancestro del toro '{toro_t}'"

        comunes = []
        for aid in sorted(niv_vaca.keys() & niv_toro.keys()):
            f = _ficha(aid)
            sexo_row = self.query_one("SELECT sexo FROM animales WHERE id_animal = ?", (aid,))
            sexo = sexo_row["sexo"] if sexo_row else None
            comunes.append({
                "tag": f["tag"],
                "nombre": f["nombre"],
                "parentesco_vaca": self._etiqueta_parentesco(niv_vaca[aid], sexo),
                "parentesco_toro": self._etiqueta_parentesco(niv_toro[aid], sexo),
            })

        if relacion or comunes:
            if relacion:
                detalle = f"Parentesco directo: {relacion}."
            else:
                primero = comunes[0]
                detalle = (
                    f"Comparten a '{primero['tag']}' "
                    f"({primero['parentesco_vaca']} de la vaca, "
                    f"{primero['parentesco_toro']} del toro)"
                    + (f" y {len(comunes) - 1} ancestro(s) más" if len(comunes) > 1 else "")
                    + "."
                )
            return {
                "evaluable": True, "apto": False, "veredicto": "NO RECOMENDADO",
                "relacion_directa": relacion, "ancestros_comunes": comunes,
                "padres_conocidos_vaca": padres_vaca, "padres_conocidos_toro": padres_toro,
                "pedigree_completo": padres_vaca == 2 and padres_toro == 2,
                "advertencia": None, "detalle": detalle,
            }

        advertencia = None
        if padres_vaca < 2 or padres_toro < 2:
            faltantes = []
            if padres_vaca < 2:
                faltantes.append(f"vaca '{vaca_t}' ({padres_vaca}/2 padres)")
            if padres_toro < 2:
                faltantes.append(f"toro '{toro_t}' ({padres_toro}/2 padres)")
            advertencia = "Pedigrí parcial, falta registrar: " + "; ".join(faltantes) + "."
        return {
            "evaluable": True, "apto": True, "veredicto": "APTO",
            "relacion_directa": None, "ancestros_comunes": [],
            "padres_conocidos_vaca": padres_vaca, "padres_conocidos_toro": padres_toro,
            "pedigree_completo": padres_vaca == 2 and padres_toro == 2,
            "advertencia": advertencia,
            "detalle": "Sin parentesco conocido en 3 generaciones.",
        }

    def metricas_perdidas_reproductivas(self) -> dict:
        """Pérdidas gestacionales y distocias (cierre Fase 5.2).

        Pérdidas = ABORTO/REABSORCION/MOMIFICACION/MACERACION/MUERTE_FETAL.
        Un parto GEMELAR cuenta como UN evento (2 filas). Tasa de pérdida =
        pérdidas / (partos + pérdidas). Tasa de distocia = partos difíciles /
        partos (PARTO/GEMELAR). Solo lectura.
        """
        tipos_perdida = tuple(t for t in TIPOS_EVENTO_SIN_CRIA)
        try:
            filas = self.query(
                "SELECT p.id, p.vaca_id, p.fecha, "
                "COALESCE(p.tipo_evento, 'PARTO') AS tipo_evento, "
                "COALESCE(p.distocia, 0) AS distocia, "
                "COALESCE(p.estado_cria, '') AS estado_cria, "
                "a.tag AS vaca_tag "
                "FROM partos p LEFT JOIN animales a ON a.id_animal = p.vaca_id "
                "WHERE p.vaca_id IS NOT NULL"
            )
        except Exception:
            return {
                "partos": 0, "perdidas": 0, "tasa_perdida_pct": 0.0,
                "por_tipo": {}, "distocias": 0, "tasa_distocia_pct": 0.0,
                "crias_muertas_parto": 0, "recientes": [], "reincidentes": [],
            }
        partos_nac: set = set()
        distocias_nac: set = set()
        perdidas = 0
        por_tipo: dict[str, int] = {}
        crias_muertas = 0
        recientes: list[dict] = []
        por_vaca: dict[str, int] = {}
        for r in filas:
            tipo = str(r["tipo_evento"] or "PARTO").upper()
            clave_nac = (r["vaca_id"], str(r["fecha"] or "")[:10])
            if tipo in tipos_perdida:
                perdidas += 1
                por_tipo[tipo] = por_tipo.get(tipo, 0) + 1
                tag_v = r["vaca_tag"] or str(r["vaca_id"])
                por_vaca[tag_v] = por_vaca.get(tag_v, 0) + 1
                recientes.append({
                    "vaca": tag_v, "fecha": r["fecha"],
                    "tipo_evento": tipo,
                })
            else:
                partos_nac.add(clave_nac)
                if (r["distocia"] or 0):
                    distocias_nac.add(clave_nac)
                if str(r["estado_cria"] or "").upper() == "MUERTO":
                    crias_muertas += 1
        n_partos = len(partos_nac)
        n_dist = len(distocias_nac)
        total_ev = n_partos + perdidas
        recientes.sort(key=lambda x: str(x["fecha"] or ""), reverse=True)
        reincidentes = [
            {"vaca": tag_v, "perdidas": n}
            for tag_v, n in sorted(por_vaca.items(), key=lambda kv: -kv[1])
            if n >= 2
        ]
        return {
            "partos": n_partos,
            "perdidas": perdidas,
            "tasa_perdida_pct": round(perdidas / total_ev * 100, 1) if total_ev else 0.0,
            "por_tipo": por_tipo,
            "distocias": n_dist,
            "tasa_distocia_pct": round(n_dist / n_partos * 100, 1) if n_partos else 0.0,
            "crias_muertas_parto": crias_muertas,
            "recientes": recientes[:10],
            "reincidentes": reincidentes,
        }

    def marcar_historicos_sg(self) -> int:
        """Marca como HISTORICO los animales asignados a potreros numéricos viejos (01-23) de SG."""
        cur = self.conn.execute(
            """
            UPDATE animales
            SET estado = 'HISTORICO'
            WHERE estado = 'ACTIVO'
              AND potrero_id IN (
                  SELECT id FROM potreros
                  WHERE codigo GLOB '[0-9][0-9]' OR codigo GLOB '[0-9]'
              )
            """
        )
        self.conn.commit()
        return cur.rowcount

    def marcar_pajuelas_historicas_inactivas(self) -> int:
        """Marca como INACTIVO el catálogo histórico de pajuelas de SG (ingresos < 2022 o SG-CANASTA)."""
        cur = self.conn.execute(
            """
            UPDATE pajuelas_inventario
            SET estado = 'INACTIVO'
            WHERE (fecha_ingreso IS NOT NULL AND fecha_ingreso < '2022-01-01' OR canastilla = 'SG-CANASTA')
              AND COALESCE(estado, 'ACTIVO') = 'ACTIVO'
            """
        )
        self.conn.commit()
        return cur.rowcount

    marcar_pajillas_historicas_inactivas = marcar_pajuelas_historicas_inactivas

    # ------------------------------------------------------------------ #
    # Geolocalización GPS y Rondas de Inspección de Potrero
    # ------------------------------------------------------------------ #
    def detectar_potrero_gps(self, lat: float, lon: float) -> Optional[dict[str, Any]]:
        """Determina en qué potrero está ubicado un punto GPS (lat, lon).
        
        Evalúa primero pertenencia estricta en el polígono WGS84 (geom_wkt_4326).
        Si cae fuera por margen de precisión GPS (ej. cerca/saladero al borde),
        calcula distancia al potrero más cercano con un umbral de hasta 150m.
        """
        try:
            lat_f = float(lat)
            lon_f = float(lon)
        except (ValueError, TypeError):
            return None

        potreros = self.query(
            "SELECT id, nombre, codigo, geom_wkt_4326, centroide_lat, centroide_lon, area_has "
            "FROM potreros WHERE geom_wkt_4326 IS NOT NULL"
        )
        if not potreros:
            return None

        # Intento con shapely (geometría exacta)
        try:
            from shapely import wkt as shapely_wkt
            from shapely.geometry import Point

            pt = Point(lon_f, lat_f)  # WKT usa (x=lon, y=lat)
            candidato_cercano = None
            dist_min_grados = float("inf")

            for p in potreros:
                dp = dict(p)
                wkt_str = dp.get("geom_wkt_4326")
                if not wkt_str:
                    continue
                try:
                    poly = shapely_wkt.loads(wkt_str)
                    if poly.contains(pt):
                        return {
                            "id": dp["id"],
                            "nombre": dp.get("nombre") or dp.get("codigo") or f"Potrero {dp['id']}",
                            "codigo": dp.get("codigo"),
                            "area_has": dp.get("area_has"),
                            "distancia_m": 0.0,
                            "dentro": True,
                        }
                    d = poly.distance(pt)
                    if d < dist_min_grados:
                        dist_min_grados = d
                        candidato_cercano = dp
                except Exception:
                    continue

            # 1 grado aprox 111.000 metros en el ecuador
            dist_metros = dist_min_grados * 111320.0
            if candidato_cercano and dist_metros <= 650.0:
                nom = candidato_cercano.get("nombre") or candidato_cercano.get("codigo") or f"Potrero {candidato_cercano['id']}"
                if dist_metros > 120.0:
                    nom = f"Cerca a {nom} (Instalaciones)"
                return {
                    "id": candidato_cercano["id"],
                    "nombre": nom,
                    "codigo": candidato_cercano.get("codigo"),
                    "area_has": candidato_cercano.get("area_has"),
                    "distancia_m": round(dist_metros, 1),
                    "dentro": dist_metros <= 25.0,
                }
        except Exception as e:
            logger.warning("Fallo al evaluar WKT con shapely en detectar_potrero_gps: %s", e)

        # Fallback euclidiano con centroides si shapely falla
        candidato = None
        min_dist_m = float("inf")
        for p in potreros:
            dp = dict(p)
            clat = dp.get("centroide_lat")
            clon = dp.get("centroide_lon")
            if clat is None or clon is None:
                continue
            d_grados = ((lat_f - float(clat)) ** 2 + (lon_f - float(clon)) ** 2) ** 0.5
            d_m = d_grados * 111320.0
            if d_m < min_dist_m:
                min_dist_m = d_m
                candidato = dp

        if candidato and min_dist_m <= 850.0:
            nom = candidato.get("nombre") or candidato.get("codigo") or f"Potrero {candidato['id']}"
            if min_dist_m > 150.0:
                nom = f"Cerca a {nom} (Instalaciones)"
            return {
                "id": candidato["id"],
                "nombre": nom,
                "codigo": candidato["codigo"],
                "area_has": candidato["area_has"],
                "distancia_m": round(min_dist_m, 1),
                "dentro": min_dist_m <= 60.0,
            }
        return None

    def registrar_ronda_campo(self, user_id: Optional[int] = None,
                              usuario_nombre: Optional[str] = None,
                              fecha: Optional[str] = None,
                              hora: Optional[str] = None,
                              lat: Optional[float] = None,
                              lon: Optional[float] = None,
                              potrero_id: Optional[int] = None,
                              potrero_nombre: Optional[str] = None,
                              punto_control: Optional[str] = None,
                              notas: Optional[str] = None) -> int:
        """Registra un punto de verificación o recorrido GPS en campo."""
        f = iso(fecha) or date.today().isoformat()
        h = hora or datetime.now().strftime("%H:%M:%S")
        
        # Si no se pasó potrero pero hay coordenadas, intentar autodetectar
        if potrero_id is None and lat is not None and lon is not None:
            det = self.detectar_potrero_gps(float(lat), float(lon))
            if det:
                potrero_id = det["id"]
                if not potrero_nombre:
                    potrero_nombre = det["nombre"]

        return self.insert("rondas_campo", {
            "user_id": user_id,
            "usuario_nombre": usuario_nombre,
            "fecha": f,
            "hora": h,
            "lat": float(lat) if lat is not None else 0.0,
            "lon": float(lon) if lon is not None else 0.0,
            "potrero_id": potrero_id,
            "potrero_nombre": potrero_nombre,
            "punto_control": punto_control or "recorrido",
            "notas": notas,
            "creado_en": self._ahora(),
        })

    def listar_rondas_campo(self, fecha: Optional[str] = None, limite: int = 50) -> list[sqlite3.Row]:
        """Consulta las últimas rondas o revisiones de potrero."""
        if fecha:
            return self.query(
                "SELECT * FROM rondas_campo WHERE fecha = ? ORDER BY hora DESC, id DESC LIMIT ?",
                (iso(fecha), limite)
            )
        return self.query(
            "SELECT * FROM rondas_campo ORDER BY fecha DESC, hora DESC, id DESC LIMIT ?",
            (limite,)
        )

    def registrar_telemetria_gps(self, user_id: Optional[int] = None,
                                usuario_nombre: Optional[str] = None,
                                rol: Optional[str] = None,
                                lat: Optional[float] = None,
                                lon: Optional[float] = None,
                                precision_m: Optional[float] = None,
                                evento_origen: Optional[str] = None,
                                fecha: Optional[str] = None,
                                hora: Optional[str] = None) -> Optional[int]:
        """Registra un punto de telemetría y movimiento de operario en la finca."""
        if lat is None or lon is None:
            return None
        try:
            lat_f = float(lat)
            lon_f = float(lon)
        except (ValueError, TypeError):
            return None

        try:
            acc_f = float(precision_m) if precision_m is not None else None
        except (ValueError, TypeError):
            acc_f = None
        if acc_f is not None and acc_f > PRECISION_GPS_MAX_M:
            logger.info("Telemetría GPS descartada: precisión ±%.0f m.", acc_f)
            return None

        f = iso(fecha) or date.today().isoformat()
        h = hora or datetime.now().strftime("%H:%M:%S")

        det = self.detectar_potrero_gps(lat_f, lon_f)
        if not det:
            c_finca = self.query_one("SELECT AVG(centroide_lat) as clat, AVG(centroide_lon) as clon FROM potreros WHERE geom_wkt_4326 IS NOT NULL")
            if c_finca and c_finca["clat"] is not None and c_finca["clon"] is not None:
                d_c = (((lat_f - float(c_finca["clat"])) ** 2 + (lon_f - float(c_finca["clon"])) ** 2) ** 0.5) * 111320.0
                if d_c <= 3500.0:
                    det = {
                        "id": None,
                        "nombre": "Casa / Corrales / Finca",
                        "distancia_m": round(d_c, 1),
                        "dentro": False,
                    }
            if not det:
                logger.info("Telemetría GPS descartada: coordenadas (%.6f, %.6f) fuera del perímetro de la finca.", lat_f, lon_f)
                return None

        pot_id = det["id"]
        pot_nom = det["nombre"]
        dist_m = det.get("distancia_m", 0.0)
        dentro = 1 if det.get("dentro", True) else 0

        return self.insert("telemetria_gps", {
            "user_id": user_id,
            "usuario_nombre": usuario_nombre,
            "rol": rol,
            "fecha": f,
            "hora": h,
            "lat": lat_f,
            "lon": lon_f,
            "precision_m": acc_f,
            "potrero_id": pot_id,
            "potrero_nombre": pot_nom,
            "distancia_m": dist_m,
            "dentro_finca": dentro,
            "evento_origen": evento_origen or "interaccion_app",
            "creado_en": self._ahora(),
        })

    def listar_telemetria_gps(self, fecha: Optional[str] = None,
                             user_id: Optional[int] = None,
                             limite: int = 300) -> list[sqlite3.Row]:
        """Lista puntos cronológicos de telemetría de operarios."""
        f_iso = iso(fecha) if fecha else date.today().isoformat()
        # Se toman los ÚLTIMOS `limite` puntos del día (y se devuelven en orden
        # cronológico). Antes era ASC + LIMIT: un día con muchos puntos perdía
        # toda la tarde y la ruta parecía cortarse a media mañana.
        if user_id:
            return self.query(
                "SELECT * FROM (SELECT * FROM telemetria_gps WHERE fecha = ? AND user_id = ? AND " + SQL_GPS_PRECISO + " "
                "ORDER BY hora DESC, id DESC LIMIT ?) ORDER BY hora ASC, id ASC",
                (f_iso, int(user_id), limite)
            )
        return self.query(
            "SELECT * FROM (SELECT * FROM telemetria_gps WHERE fecha = ? AND " + SQL_GPS_PRECISO + " "
            "ORDER BY hora DESC, id DESC LIMIT ?) ORDER BY hora ASC, id ASC",
            (f_iso, limite)
        )

    def resumen_rutas_operarios(self, fecha: Optional[str] = None) -> list[dict[str, Any]]:
        """Genera resumen cronológico y secuencia de potreros visitados por operario."""
        f_iso = iso(fecha) if fecha else date.today().isoformat()
        puntos = self.listar_telemetria_gps(fecha=f_iso, limite=1000)

        # Agrupar por usuario
        por_usuario: dict[Any, list[dict]] = {}
        for p in puntos:
            dp = dict(p)
            uid = dp.get("user_id") or dp.get("usuario_nombre") or "Anonimo"
            por_usuario.setdefault(uid, []).append(dp)

        resumen = []
        for uid, pts in por_usuario.items():
            if not pts:
                continue
            u_nom = pts[0].get("usuario_nombre") or f"Usuario {uid}"
            u_rol = pts[0].get("rol") or "TRABAJADOR"
            hora_inicio = pts[0].get("hora")
            hora_fin = pts[-1].get("hora")

            secuencia_potreros = secuencia_potreros_estable(pts)

            resumen.append({
                "user_id": uid,
                "usuario_nombre": u_nom,
                "rol": u_rol,
                "fecha": f_iso,
                "total_puntos": len(pts),
                "hora_inicio": hora_inicio,
                "hora_fin": hora_fin,
                "secuencia_potreros": secuencia_potreros,
                "puntos": pts,
            })
        return resumen

    # ------------------------------------------------------------------ #
    # Presencia y usuarios en línea en tiempo real
    # ------------------------------------------------------------------ #
    def registrar_presencia(
        self,
        user_id: int | str,
        nombre: str = "",
        rol: str = "",
        canal: str = "PWA",
        ip: str = "",
        detalles: str = "",
    ) -> None:
        """Registra o actualiza el latido/actividad de un usuario (para presencia en vivo)."""
        if not user_id:
            return
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._ensure_presencia_table()
        sql = """
            INSERT INTO usuarios_presencia (user_id, nombre, rol, canal, ip, ultima_actividad, detalles)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                nombre = CASE WHEN excluded.nombre != '' THEN excluded.nombre ELSE usuarios_presencia.nombre END,
                rol = CASE WHEN excluded.rol != '' THEN excluded.rol ELSE usuarios_presencia.rol END,
                canal = excluded.canal,
                ip = CASE WHEN excluded.ip != '' THEN excluded.ip ELSE usuarios_presencia.ip END,
                ultima_actividad = excluded.ultima_actividad,
                detalles = CASE WHEN excluded.detalles != '' THEN excluded.detalles ELSE usuarios_presencia.detalles END
        """
        try:
            self.execute(sql, (str(user_id), nombre, rol, canal, ip, now_iso, detalles))
        except Exception as e:
            logger.debug("Error al registrar presencia de usuario %s: %s", user_id, e)

    def _ensure_presencia_table(self) -> None:
        try:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS usuarios_presencia (
                    user_id TEXT PRIMARY KEY,
                    nombre TEXT,
                    rol TEXT,
                    canal TEXT,
                    ip TEXT,
                    ultima_actividad TEXT,
                    detalles TEXT
                )
            """)
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_presencia_actividad ON usuarios_presencia(ultima_actividad)")
        except Exception:
            pass

    def obtener_usuarios_presencia(self) -> dict[str, dict]:
        """Devuelve un mapa {str(user_id): info_presencia} con cálculo de estado en línea."""
        self._ensure_presencia_table()
        try:
            filas = self.query("SELECT * FROM usuarios_presencia")
        except Exception as e:
            logger.debug("Error al consultar usuarios_presencia: %s", e)
            return {}

        now = datetime.now(timezone.utc)
        res = {}
        for r in filas:
            uid = str(r["user_id"])
            act_str = r["ultima_actividad"] or ""
            en_linea = False
            estado = "offline"
            segundos_diff = 999999
            hace_texto = "Nunca"

            if act_str:
                try:
                    limpio = act_str.strip()
                    if limpio.endswith("Z"):
                        dt_act = datetime.fromisoformat(limpio.replace("Z", "+00:00"))
                    elif "+" in limpio or "-" in limpio[10:]:
                        dt_act = datetime.fromisoformat(limpio)
                    else:
                        dt_act = datetime.fromisoformat(limpio).replace(tzinfo=timezone.utc)
                    segundos_diff = max(0, int((now - dt_act).total_seconds()))
                    if segundos_diff <= 300:  # 5 minutos
                        en_linea = True
                        estado = "online"
                        hace_texto = "En línea ahora" if segundos_diff < 60 else f"Hace {segundos_diff // 60}m"
                    elif segundos_diff <= 1800:  # 30 minutos
                        estado = "reciente"
                        hace_texto = f"Hace {segundos_diff // 60}m"
                    elif segundos_diff < 86400:  # 24 horas
                        horas = segundos_diff // 3600
                        hace_texto = f"Hace {horas}h"
                    else:
                        dias = segundos_diff // 86400
                        hace_texto = f"Hace {dias}d"
                except Exception:
                    pass

            res[uid] = {
                "user_id": r["user_id"],
                "nombre": r["nombre"] or "",
                "rol": r["rol"] or "",
                "canal": r["canal"] or "PWA",
                "ip": r["ip"] or "",
                "ultima_actividad": act_str,
                "en_linea": en_linea,
                "estado": estado,
                "segundos_desde": segundos_diff,
                "hace_texto": hace_texto,
                "detalles": r["detalles"] or "",
            }
        return res

    # ------------------------------------------------------------------ #
    # Chat de equipo: canal general (broadcast) + mensajes directos 1:1
    # ------------------------------------------------------------------ #
    def registrar_mensaje_equipo(
        self, user_id: Optional[int], nombre: str, rol: str, texto: str,
        para_user_id: Optional[int] = None,
    ) -> int:
        """Publica un mensaje en el canal general (``para_user_id=None``) o
        como mensaje directo a ese usuario."""
        return self.insert("mensajes_equipo", dict(
            user_id=user_id,
            nombre=(nombre or "Usuario").strip(),
            rol=(rol or "TRABAJADOR").strip().upper(),
            texto=texto.strip(),
            creado_en=self._ahora(),
            para_user_id=para_user_id,
        ))

    def obtener_mensaje_equipo(self, id_mensaje: int) -> Optional[sqlite3.Row]:
        """Consulta un mensaje puntual (usado para verificar autoría antes de borrar)."""
        return self.query_one("SELECT * FROM mensajes_equipo WHERE id = ?", (id_mensaje,))

    def listar_mensajes_equipo(self, despues_de_id: int = 0, limite: int = 50) -> list[sqlite3.Row]:
        """Lista mensajes del canal general en orden cronológico ascendente.

        Nunca incluye mensajes directos. ``despues_de_id=0`` es la carga
        inicial (últimos ``limite`` mensajes); ``despues_de_id>0`` es el
        polling incremental (todo lo publicado después de ese id, con tope
        ``limite``)."""
        return self._listar_mensajes("para_user_id IS NULL", (), despues_de_id, limite)

    def listar_mensajes_directos(
        self, yo: int, otro: int, despues_de_id: int = 0, limite: int = 50,
    ) -> list[sqlite3.Row]:
        """Conversación privada entre ``yo`` y ``otro`` (ambos sentidos),
        con la misma paginación que :meth:`listar_mensajes_equipo`."""
        return self._listar_mensajes(
            "((user_id = ? AND para_user_id = ?) OR (user_id = ? AND para_user_id = ?))",
            (yo, otro, otro, yo), despues_de_id, limite,
        )

    def _listar_mensajes(self, filtro: str, params: tuple, despues_de_id: int, limite: int) -> list[sqlite3.Row]:
        limite = max(1, min(int(limite or 50), 200))
        if despues_de_id > 0:
            return self.query(
                f"SELECT * FROM mensajes_equipo WHERE {filtro} AND id > ? ORDER BY id ASC LIMIT ?",
                (*params, despues_de_id, limite),
            )
        filas = self.query(
            f"SELECT * FROM mensajes_equipo WHERE {filtro} ORDER BY id DESC LIMIT ?",
            (*params, limite),
        )
        return list(reversed(filas))

    def marcar_directos_leidos(self, yo: int, de: int) -> int:
        """Marca como leídos los mensajes directos que ``de`` le mandó a ``yo``."""
        cur = self.conn.execute(
            "UPDATE mensajes_equipo SET leido_en = ? "
            "WHERE para_user_id = ? AND user_id = ? AND leido_en IS NULL",
            (self._ahora(), yo, de),
        )
        self.conn.commit()
        return cur.rowcount

    def resumen_directos(self, yo: int) -> dict[int, dict[str, Any]]:
        """Por cada persona con la que ``yo`` tiene conversación privada:
        mensajes sin leer, último texto y su id/fecha (para la lista de chats)."""
        filas = self.query(
            """
            SELECT CASE WHEN user_id = ? THEN para_user_id ELSE user_id END AS otro,
                   SUM(CASE WHEN para_user_id = ? AND leido_en IS NULL THEN 1 ELSE 0 END) AS no_leidos,
                   MAX(id) AS ultimo_id
            FROM mensajes_equipo
            WHERE para_user_id IS NOT NULL AND (user_id = ? OR para_user_id = ?)
            GROUP BY otro
            """,
            (yo, yo, yo, yo),
        )
        res: dict[int, dict[str, Any]] = {}
        for f in filas:
            ult = self.obtener_mensaje_equipo(f["ultimo_id"])
            res[int(f["otro"])] = {
                "no_leidos": int(f["no_leidos"] or 0),
                "ultimo_id": f["ultimo_id"],
                "ultimo_texto": ult["texto"] if ult else "",
                "ultimo_en": ult["creado_en"] if ult else None,
                "ultimo_mio": bool(ult and ult["user_id"] == yo),
            }
        return res

    def eliminar_mensaje_equipo(self, id_mensaje: int) -> bool:
        """Borra un mensaje del canal de equipo. La verificación de si el
        solicitante puede borrarlo (autor u OWNER/ADMIN) se resuelve en la
        ruta Flask, no aquí -- igual que /api/usuarios/<id>/eliminar."""
        existente = self.query_one("SELECT id FROM mensajes_equipo WHERE id = ?", (id_mensaje,))
        if not existente:
            return False
        self.execute("DELETE FROM mensajes_equipo WHERE id = ?", (id_mensaje,))
        return True

    def vaciar_mensajes_equipo(self) -> bool:
        """Elimina todos los mensajes del canal de equipo (moderación / reset por admin)."""
        self.execute("DELETE FROM mensajes_equipo")
        return True

    # ------------------------------------------------------------------ #
    # Bandeja "Por revisar" (eventos delicados de trabajadores)
    # ------------------------------------------------------------------ #
    def crear_pendiente(self, *, origen: str, tipo: str, datos: dict, fecha: Optional[str] = None,
                        animal_tag: Optional[str] = None, resumen: Optional[str] = None,
                        registrado_por: Optional[int] = None, registrado_por_nombre: Optional[str] = None,
                        canal: Optional[str] = None) -> int:
        """Guarda un evento en pausa hasta que un OWNER/ADMIN lo revise."""
        return self.insert("registros_pendientes", dict(
            origen=origen, tipo=tipo, datos_json=json.dumps(datos or {}, ensure_ascii=False, default=str),
            fecha=fecha, animal_tag=(str(animal_tag).strip() or None) if animal_tag else None,
            resumen=resumen, registrado_por=registrado_por,
            registrado_por_nombre=registrado_por_nombre, canal=canal,
            creado_en=self._ahora(), estado="PENDIENTE",
        ))

    def _fila_pendiente(self, fila: sqlite3.Row) -> dict:
        d = dict(fila)
        try:
            d["datos"] = json.loads(d.pop("datos_json") or "{}")
        except (TypeError, ValueError):
            d["datos"] = {}
        return d

    def listar_pendientes(self, estado: str = "PENDIENTE", limite: int = 100) -> list[dict]:
        """Pendientes en orden de llegada; con estado='REVISADOS' los últimos
        aprobados/rechazados (más reciente primero)."""
        limite = max(1, min(int(limite or 100), 500))
        if estado == "REVISADOS":
            filas = self.query(
                "SELECT * FROM registros_pendientes WHERE estado IN ('APROBADO', 'RECHAZADO') "
                "ORDER BY revisado_en DESC, id DESC LIMIT ?", (limite,))
        else:
            filas = self.query(
                "SELECT * FROM registros_pendientes WHERE estado = ? ORDER BY creado_en, id LIMIT ?",
                (estado, limite))
        return [self._fila_pendiente(f) for f in filas]

    def contar_pendientes(self) -> int:
        fila = self.query_one("SELECT COUNT(*) AS n FROM registros_pendientes WHERE estado = 'PENDIENTE'")
        return int(fila["n"]) if fila else 0

    def obtener_pendiente(self, pid: int) -> Optional[dict]:
        fila = self.query_one("SELECT * FROM registros_pendientes WHERE id = ?", (pid,))
        return self._fila_pendiente(fila) if fila else None

    def tomar_pendiente(self, pid: int) -> bool:
        """Marca el pendiente como APLICANDO solo si sigue PENDIENTE, para que
        dos revisores a la vez no lo apliquen dos veces."""
        cur = self.execute(
            "UPDATE registros_pendientes SET estado = 'APLICANDO' WHERE id = ? AND estado = 'PENDIENTE'", (pid,))
        return cur.rowcount == 1

    def soltar_pendiente(self, pid: int) -> None:
        """Devuelve a PENDIENTE un registro que no se pudo aplicar."""
        self.execute(
            "UPDATE registros_pendientes SET estado = 'PENDIENTE' WHERE id = ? AND estado = 'APLICANDO'", (pid,))

    def cerrar_pendiente(self, pid: int, estado: str, revisado_por: Optional[int] = None,
                         revisado_por_nombre: Optional[str] = None, nota: Optional[str] = None,
                         datos: Optional[dict] = None, resumen: Optional[str] = None) -> bool:
        """Cierra un pendiente como APROBADO o RECHAZADO. ``datos`` guarda la
        versión corregida, si el revisor cambió algo antes de aprobar."""
        if estado not in ("APROBADO", "RECHAZADO"):
            raise ValueError(f"Estado de revisión inválido: {estado}")
        sets = "estado = ?, revisado_por = ?, revisado_por_nombre = ?, revisado_en = ?, nota_revision = ?"
        params: list[Any] = [estado, revisado_por, revisado_por_nombre, self._ahora(), nota]
        if datos is not None:
            sets += ", datos_json = ?"
            params.append(json.dumps(datos, ensure_ascii=False, default=str))
        if resumen:
            sets += ", resumen = ?"
            params.append(resumen)
        params.append(pid)
        cur = self.execute(
            f"UPDATE registros_pendientes SET {sets} WHERE id = ? AND estado IN ('PENDIENTE', 'APLICANDO')",
            tuple(params))
        return cur.rowcount == 1

    # ------------------------------------------------------------------ #
    # WebAuthn — login con huella / Face ID en la PWA
    # ------------------------------------------------------------------ #
    def _ensure_webauthn_table(self) -> None:
        try:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS webauthn_credenciales (
                    credencial_id TEXT PRIMARY KEY,
                    user_id INTEGER,
                    nombre_usuario TEXT,
                    clave_publica TEXT NOT NULL,
                    sign_count INTEGER NOT NULL DEFAULT 0,
                    aaguid TEXT,
                    transportes TEXT,
                    nombre_dispositivo TEXT,
                    creado_en TEXT,
                    ultimo_uso TEXT
                )
            """)
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_webauthn_credenciales_user "
                "ON webauthn_credenciales(user_id)"
            )
        except Exception:
            pass

    def guardar_credencial_webauthn(self, credencial_id: str, clave_publica: str,
                                    user_id: Optional[int] = None,
                                    nombre_usuario: Optional[str] = None,
                                    sign_count: int = 0, aaguid: Optional[str] = None,
                                    transportes: Optional[str] = None,
                                    nombre_dispositivo: Optional[str] = None) -> bool:
        """Guarda o reemplaza una credencial WebAuthn (idempotente por id)."""
        self._ensure_webauthn_table()
        ahora = datetime.now(timezone.utc).isoformat()
        uid = int(user_id) if user_id is not None else None
        self.execute(
            """
            INSERT INTO webauthn_credenciales
                (credencial_id, user_id, nombre_usuario, clave_publica, sign_count,
                 aaguid, transportes, nombre_dispositivo, creado_en, ultimo_uso)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(credencial_id) DO UPDATE SET
                user_id = excluded.user_id,
                nombre_usuario = excluded.nombre_usuario,
                clave_publica = excluded.clave_publica,
                sign_count = excluded.sign_count,
                aaguid = excluded.aaguid,
                transportes = excluded.transportes,
                nombre_dispositivo = excluded.nombre_dispositivo,
                ultimo_uso = excluded.ultimo_uso
            """,
            (str(credencial_id), uid, nombre_usuario, str(clave_publica), int(sign_count),
             aaguid, transportes, nombre_dispositivo, ahora, ahora),
        )
        return True

    def obtener_credencial_webauthn(self, credencial_id: str) -> Optional[dict[str, Any]]:
        """Devuelve la credencial por su id (base64url) o None."""
        self._ensure_webauthn_table()
        fila = self.query_one(
            "SELECT * FROM webauthn_credenciales WHERE credencial_id = ?",
            (str(credencial_id),),
        )
        return dict(fila) if fila else None

    def listar_credenciales_webauthn(self, user_id: Optional[int] = None) -> list[dict[str, Any]]:
        """Todas las credenciales (admin) o las de un usuario concreto.

        Ojo: ``user_id=None`` significa "todas" (uso OWNER/ADMIN). Para las
        credenciales de una sesión con clave maestra (user_id NULL) usar
        ``listar_credenciales_de_usuario(None)``.
        """
        self._ensure_webauthn_table()
        if user_id is None:
            filas = self.query("SELECT * FROM webauthn_credenciales ORDER BY creado_en DESC")
        else:
            filas = self.query(
                "SELECT * FROM webauthn_credenciales WHERE user_id = ? ORDER BY creado_en DESC",
                (int(user_id),),
            )
        return [dict(f) for f in filas]

    def listar_credenciales_de_usuario(self, user_id: Optional[int]) -> list[dict[str, Any]]:
        """Credenciales que pertenecen a la sesión actual (user_id NULL incluido)."""
        self._ensure_webauthn_table()
        if user_id is None:
            filas = self.query(
                "SELECT * FROM webauthn_credenciales WHERE user_id IS NULL ORDER BY creado_en DESC"
            )
        else:
            filas = self.query(
                "SELECT * FROM webauthn_credenciales WHERE user_id IS NULL OR user_id = ? "
                "ORDER BY creado_en DESC",
                (int(user_id),),
            )
        return [dict(f) for f in filas]

    def contar_credenciales_webauthn(self, user_id: Optional[int] = None) -> int:
        """Cuenta las credenciales de un usuario (o todas si user_id=None)."""
        self._ensure_webauthn_table()
        if user_id is None:
            fila = self.query_one("SELECT COUNT(*) AS n FROM webauthn_credenciales")
        else:
            fila = self.query_one(
                "SELECT COUNT(*) AS n FROM webauthn_credenciales "
                "WHERE user_id IS NULL OR user_id = ?",
                (int(user_id),),
            )
        return int(fila["n"]) if fila else 0

    def hay_credenciales_webauthn(self) -> bool:
        """True si existe al menos una credencial registrada."""
        self._ensure_webauthn_table()
        return self.query_one("SELECT 1 AS hay FROM webauthn_credenciales LIMIT 1") is not None

    def actualizar_uso_credencial_webauthn(self, credencial_id: str, sign_count: int) -> None:
        """Actualiza el contador de firmas y la fecha de último uso."""
        self._ensure_webauthn_table()
        ahora = datetime.now(timezone.utc).isoformat()
        self.execute(
            "UPDATE webauthn_credenciales SET sign_count = ?, ultimo_uso = ? WHERE credencial_id = ?",
            (int(sign_count), ahora, str(credencial_id)),
        )

    def borrar_credencial_webauthn(self, credencial_id: str) -> bool:
        """Elimina (revoca) una credencial. True si existía."""
        self._ensure_webauthn_table()
        cursor = self.execute(
            "DELETE FROM webauthn_credenciales WHERE credencial_id = ?",
            (str(credencial_id),),
        )
        return cursor.rowcount > 0

    # ------------------------------------------------------------------ #
    # Web Push Notifications (PWA)
    # ------------------------------------------------------------------ #
    def _ensure_push_table(self) -> None:
        try:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS push_suscripciones (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT,
                    endpoint TEXT UNIQUE,
                    p256dh TEXT,
                    auth TEXT,
                    creado_en TEXT,
                    ultimo_uso TEXT
                )
            """)
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_push_user ON push_suscripciones(user_id)")
            # Avisos push ya enviados por el programador (clave única por
            # evento): así un parto atrasado o un retiro no se repite cada 30 min.
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS push_enviados (clave TEXT PRIMARY KEY, enviado_en TEXT)")
        except Exception:
            pass

    def guardar_push_suscripcion(self, endpoint: str, user_id: Optional[str] = None,
                                 p256dh: Optional[str] = None, auth: Optional[str] = None) -> int:
        """Registra o actualiza una suscripción de navegador para notificaciones Web Push."""
        self._ensure_push_table()
        ahora = datetime.now(timezone.utc).isoformat()
        sql = """
            INSERT INTO push_suscripciones (user_id, endpoint, p256dh, auth, creado_en, ultimo_uso)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                user_id = CASE WHEN excluded.user_id IS NOT NULL THEN excluded.user_id ELSE push_suscripciones.user_id END,
                p256dh = CASE WHEN excluded.p256dh IS NOT NULL THEN excluded.p256dh ELSE push_suscripciones.p256dh END,
                auth = CASE WHEN excluded.auth IS NOT NULL THEN excluded.auth ELSE push_suscripciones.auth END,
                ultimo_uso = excluded.ultimo_uso
        """
        cursor = self.execute(sql, (str(user_id) if user_id else None, endpoint, p256dh, auth, ahora, ahora))
        return cursor.lastrowid or 1

    def eliminar_push_suscripcion(self, endpoint: str) -> bool:
        """Elimina una suscripción de notificaciones Web Push."""
        self._ensure_push_table()
        cursor = self.execute("DELETE FROM push_suscripciones WHERE endpoint = ?", (endpoint,))
        return cursor.rowcount > 0

    def listar_push_suscripciones(self, excluir_user_id: Optional[Any] = None,
                                  solo_user_ids: Optional[list] = None) -> list[dict[str, Any]]:
        """Retorna las suscripciones push activas, opcionalmente excluyendo
        a un usuario (ej. el autor de un mensaje de chat no necesita
        notificarse a sí mismo de su propio mensaje) o solo de ciertos
        usuarios (``solo_user_ids``; ``None`` en la lista = suscripciones sin
        usuario, las de quien entra con la contraseña maestra)."""
        self._ensure_push_table()
        if solo_user_ids is not None:
            ids = [str(u) for u in solo_user_ids if u is not None]
            conds = []
            if ids:
                conds.append("user_id IN (" + ",".join("?" * len(ids)) + ")")
            if any(u is None for u in solo_user_ids):
                conds.append("user_id IS NULL")
            if not conds:
                return []
            filas = self.query(
                "SELECT * FROM push_suscripciones WHERE " + " OR ".join(conds) + " ORDER BY id DESC", tuple(ids))
            return [dict(f) for f in filas]
        if excluir_user_id is not None:
            filas = self.query(
                "SELECT * FROM push_suscripciones WHERE user_id IS NULL OR user_id != ? ORDER BY id DESC",
                (str(excluir_user_id),),
            )
        else:
            filas = self.query("SELECT * FROM push_suscripciones ORDER BY id DESC")
        return [dict(f) for f in filas]

    def push_ya_enviado(self, clave: str) -> bool:
        self._ensure_push_table()
        return self.query_one("SELECT 1 FROM push_enviados WHERE clave = ?", (clave,)) is not None

    def marcar_push_enviado(self, clave: str) -> None:
        self._ensure_push_table()
        self.execute("INSERT OR IGNORE INTO push_enviados (clave, enviado_en) VALUES (?, ?)",
                     (clave, datetime.now(timezone.utc).isoformat()))

    def alertas_pendientes_push(self) -> list[dict[str, Any]]:
        """Genera la lista de notificaciones de alta prioridad para campo (retiros, celos, Voisin, termo)."""
        hoy_iso = date.today().isoformat()
        alertas = []

        # 1. Retiros sanitarios activos (solo animales del hato presente)
        try:
            retiros = self.query(
                """
                SELECT a.tag,
                       MAX(CASE WHEN t.fecha_fin_retiro_leche >= ? THEN 1 ELSE 0 END) AS leche,
                       MAX(CASE WHEN t.fecha_fin_retiro_carne >= ? THEN 1 ELSE 0 END) AS carne
                FROM tratamientos t
                JOIN animales a ON a.id_animal = t.animal_id
                WHERE a.estado = 'ACTIVO' AND t.fecha <= ?
                  AND (t.fecha_fin_retiro_leche >= ? OR t.fecha_fin_retiro_carne >= ?)
                GROUP BY a.id_animal, a.tag
                ORDER BY a.tag
                """,
                (hoy_iso, hoy_iso, hoy_iso, hoy_iso, hoy_iso),
            )
            if retiros:
                c_carne = sum(1 for r in retiros if r["carne"])
                c_leche = sum(1 for r in retiros if r["leche"])
                tags_str = ", ".join(str(r["tag"]) for r in retiros[:3])
                if len(retiros) > 3:
                    tags_str += f" (+{len(retiros)-3})"
                alertas.append({
                    "id": f"retiro-{hoy_iso}",
                    "tipo": "SANIDAD",
                    "titulo": f"⚠️ {len(retiros)} animales en Retiro Sanitario",
                    "cuerpo": f"Animales tratados: {tags_str}. Leche bloqueada: {c_leche}, Carne: {c_carne}.",
                    "tag": "retiro-sanitario",
                    "icono": "/static/icon-192.png",
                    "url": "/?v=sanidad",
                    "urgencia": "alta",
                })
        except Exception as e:
            logger.warning("Error obteniendo retiros para push: %s", e)

        # 2. Vacas a inseminar hoy según la regla AM-PM: celo AM de hoy ->
        # hoy en la tarde; celo PM de ayer -> hoy en la mañana. Antes esta
        # consulta usaba columnas inexistentes en `celos` y nunca notificaba.
        try:
            ayer_iso = (date.today() - timedelta(days=1)).isoformat()
            celos_hoy = self.query(
                """
                SELECT c.id, c.fecha, UPPER(COALESCE(c.am_pm, 'AM')) AS am_pm, a.tag
                FROM celos c
                JOIN animales a ON a.id_animal = c.vaca_id
                WHERE a.estado = 'ACTIVO'
                  AND ((c.fecha = ? AND UPPER(COALESCE(c.am_pm, 'AM')) != 'PM')
                       OR (c.fecha = ? AND UPPER(c.am_pm) = 'PM'))
                ORDER BY c.fecha DESC, c.id DESC LIMIT 5
                """,
                (hoy_iso, ayer_iso),
            )
            for ch in celos_hoy:
                tag_vaca = ch["tag"]
                if ch["am_pm"] == "PM":
                    momento, turno = "tarde de ayer", "hoy en la mañana (06:00-08:00)"
                else:
                    momento, turno = "mañana de hoy", "hoy en la tarde (16:00-18:00)"
                alertas.append({
                    "id": f"celo-{ch['id']}",
                    "tipo": "REPRO",
                    "titulo": f"🧬 Inseminar Vaca {tag_vaca} (Regla AM-PM)",
                    "cuerpo": f"Celo detectado en la {momento}. Proceder con servicio {turno}.",
                    "tag": f"celo-{tag_vaca}",
                    "icono": "/static/icon-192.png",
                    "url": f"/ficha/{tag_vaca}",
                    "urgencia": "alta",
                })
        except Exception as e:
            logger.warning("Error obteniendo celos para push: %s", e)

        # 3. Potreros con sobrepastoreo Voisin (> 3 días ocupados)
        try:
            pot_sobre = self.query(
                "SELECT nombre, dias_ocupacion FROM potreros WHERE dias_ocupacion > 3 ORDER BY dias_ocupacion DESC LIMIT 3"
            )
            for p in pot_sobre:
                alertas.append({
                    "id": f"voisin-{p['nombre']}-{hoy_iso}",
                    "tipo": "PASTURAS",
                    "titulo": f"🌿 Rotación Voisin: Potrero {p['nombre']}",
                    "cuerpo": f"Lleva {p['dias_ocupacion']} días ocupado. Trasladar lote para evitar sobrepastoreo.",
                    "tag": f"voisin-{p['nombre']}",
                    "icono": "/static/icon-192.png",
                    "url": "/?v=pasturas",
                    "urgencia": "media",
                })
        except Exception as e:
            logger.debug("Error obteniendo potreros para push: %s", e)

        # 4. Alerta de termo de nitrógeno (recarga <= 3 días)
        try:
            t_row = self.query_one(
                "SELECT dias_restantes_estimados FROM termo_nitrogeno ORDER BY id DESC LIMIT 1"
            )
            if t_row and t_row["dias_restantes_estimados"] is not None and t_row["dias_restantes_estimados"] <= 3:
                d_rest = t_row["dias_restantes_estimados"]
                alertas.append({
                    "id": f"termo-n2-{hoy_iso}",
                    "tipo": "TERMO",
                    "titulo": "❄️ N₂ Crítico en Termo Criogénico",
                    "cuerpo": f"Quedan ~{d_rest} días de autonomía. Programar recarga urgente de nitrógeno líquido.",
                    "tag": "termo-n2",
                    "icono": "/static/icon-192.png",
                    "url": "/?v=repro",
                    "urgencia": "alta",
                })
        except Exception as e:
            logger.debug("Error obteniendo termo para push: %s", e)

        return alertas

    # ---------------------------------------------------------------------------
    # Indicadores Económicos & Precios de Mercado Ganadero
    # ---------------------------------------------------------------------------
    def _ensure_precios_mercado_table(self):
        self.execute("""
            CREATE TABLE IF NOT EXISTS precios_mercado (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha TEXT NOT NULL,
                plaza TEXT NOT NULL,
                producto TEXT NOT NULL,
                precio_promedio REAL NOT NULL,
                precio_maximo REAL,
                precio_minimo REAL,
                unidad TEXT NOT NULL DEFAULT '$/kg',
                fuente TEXT,
                notas TEXT,
                creado_en TEXT
            )
        """)
        self.execute("CREATE INDEX IF NOT EXISTS idx_precios_mercado_fecha ON precios_mercado(fecha)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_precios_mercado_plaza ON precios_mercado(plaza)")
        self.execute("CREATE INDEX IF NOT EXISTS idx_precios_mercado_producto ON precios_mercado(producto)")

    def sembrar_precios_mercado_iniciales(self, forzar: bool = False):
        """Siembra datos de referencia de subastas ganaderas del Meta, Casanare y Bogotá con histórico semanal."""
        self._ensure_precios_mercado_table()

        ahora_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Semanas y matriz de referencia (julio-septiembre 2026, no cotizaciones
        # reales): ver src/integrations/mercado_semilla.py
        fechas_semanales = list(FECHAS_SEMILLA_MERCADO)

        insertadas = 0
        with self.conn:
            count_row = self.query_one("SELECT COUNT(*) AS c FROM precios_mercado")
            count = count_row["c"] if count_row else 0

            if forzar:
                # Resiembra forzada: nunca borrar precios MANUAL del usuario.
                # Solo se eliminan filas semilla/automáticas (fuente distinta de
                # MANUAL); las filas semilla se reinsertan abajo con upsert
                # (si ya existe fecha/plaza/producto se conserva).
                self.execute("DELETE FROM precios_mercado WHERE COALESCE(fuente, '') NOT LIKE 'MANUAL%'")
            else:
                # Auto-siembra solo con tabla totalmente vacía: nunca reinyectar
                # la semilla cuando ya existen datos propios (aunque haya < 4 fechas).
                if count > 0:
                    try:
                        max_row = self.query_one("SELECT MAX(fecha) AS mf FROM precios_mercado")
                        max_fecha = (max_row["mf"] if max_row else None) or None
                        if max_fecha:
                            fmax = to_date(str(max_fecha))
                            if fmax is not None:
                                dias = (date.today() - fmax).days
                            if dias > 30:
                                logger.warning(
                                    "Precios de mercado desactualizados: ultimo dato %s (hace %s dias). Actualice con /api/mercado/sincronizar",
                                    max_fecha, dias,
                                )
                    except Exception:
                        pass
                    return None
            for pz, prod, un, fu, nt, serie in PRECIOS_SEMILLA_HISTORICO:
                for idx, fec in enumerate(fechas_semanales):
                    # Si ya existe un registro para esta fecha, plaza y producto, no sobreescribir
                    existe = self.query_one(
                        "SELECT id FROM precios_mercado WHERE fecha = ? AND plaza = ? AND producto = ?",
                        (fec, pz, prod)
                    )
                    if existe:
                        continue
                    prom = serie[idx] if idx < len(serie) else serie[-1]
                    pmin = round(prom * 0.97, 0)
                    pmax = round(prom * 1.03, 0)
                    self.conn.execute("""
                        INSERT INTO precios_mercado (fecha, plaza, producto, precio_promedio, precio_maximo, precio_minimo, unidad, fuente, notas, creado_en)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (fec, pz, prod, prom, pmax, pmin, un, fu, nt, ahora_iso))
                    insertadas += 1
        return insertadas if insertadas else None

    def registrar_precio_mercado(
        self,
        plaza: str,
        producto: str,
        precio_promedio: float,
        precio_maximo: Optional[float] = None,
        precio_minimo: Optional[float] = None,
        unidad: str = "$/kg",
        fuente: str = "MANUAL",
        fecha: Optional[str] = None,
        notas: Optional[str] = None
    ) -> int:
        """Registra o actualiza una cotización de mercado para una plaza y producto."""
        self._ensure_precios_mercado_table()
        fec = fecha or date.today().isoformat()
        ahora = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        cursor = self.execute("""
            INSERT INTO precios_mercado (fecha, plaza, producto, precio_promedio, precio_maximo, precio_minimo, unidad, fuente, notas, creado_en)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (fec, plaza.upper(), producto.upper(), float(precio_promedio),
              float(precio_maximo) if precio_maximo is not None else None,
              float(precio_minimo) if precio_minimo is not None else None,
              unidad, fuente, notas, ahora))
        return cursor.lastrowid or 0

    @staticmethod
    def _precio_mercado_es_real(fuente: Optional[str], producto: Optional[str] = None) -> bool:
        """True si la cotización la anotó una persona (MANUAL) o es la TRM consultada en línea.

        La semilla jul-sep 2026 y las antiguas copias diarias "AUTOMATICO" de una
        tabla fija son valores de referencia, no precios del día.
        """
        f = (fuente or "").upper()
        if f.startswith("MANUAL"):
            return True
        return f.startswith("AUTOMATICO") and (producto or "").upper() == "DOLAR_TRM" and "REFERENCIA BASE" not in f

    def obtener_datos_mercado_completos(self) -> dict[str, Any]:
        """Consolida los indicadores de mercado, subastas, comparativas, tendencias y calculadora de flete."""
        self.sembrar_precios_mercado_iniciales()

        # Filas más recientes + cotización anterior inmediata con LAG / window functions
        sql_recientes = """
            WITH ranked AS (
                SELECT
                    id, fecha, plaza, producto, precio_promedio, precio_maximo, precio_minimo,
                    unidad, fuente, notas, creado_en,
                    ROW_NUMBER() OVER (PARTITION BY plaza, producto ORDER BY fecha DESC, id DESC) as rn
                FROM precios_mercado
            )
            SELECT
                curr.id, curr.fecha, curr.plaza, curr.producto, curr.precio_promedio, curr.precio_maximo, curr.precio_minimo,
                curr.unidad, curr.fuente, curr.notas, curr.creado_en,
                prev.precio_promedio as precio_anterior,
                prev.fecha as fecha_anterior,
                prev.fuente as fuente_anterior
            FROM ranked curr
            LEFT JOIN ranked prev ON curr.plaza = prev.plaza AND curr.producto = prev.producto AND prev.rn = 2
            WHERE curr.rn = 1
            ORDER BY curr.plaza, curr.producto
        """
        filas = [dict(r) for r in self.query(sql_recientes)]
        # La variación solo tiene sentido entre dos cotizaciones reales: con valores
        # de referencia (fijos) saldría siempre 0% o una tendencia inventada.
        for r in filas:
            r["es_referencia"] = not self._precio_mercado_es_real(r.get("fuente"), r.get("producto"))
            if r["es_referencia"] or not self._precio_mercado_es_real(r.get("fuente_anterior"), r.get("producto")):
                r["precio_anterior"] = None
                r["fecha_anterior"] = None

        # Consultar histórico temporal de las últimas 12 semanas para graficar tendencias
        sql_historico = """
            SELECT fecha, plaza, producto, precio_promedio, precio_minimo, precio_maximo
            FROM precios_mercado
            ORDER BY fecha ASC, id ASC
        """
        filas_hist = [dict(r) for r in self.query(sql_historico)]
        historial_series: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for h in filas_hist:
            pz = h["plaza"]
            pr = h["producto"]
            if pz not in historial_series:
                historial_series[pz] = {}
            if pr not in historial_series[pz]:
                historial_series[pz][pr] = []
            historial_series[pz][pr].append({
                "fecha": h["fecha"],
                "precio": float(h["precio_promedio"]),
                "min": float(h["precio_minimo"]) if h["precio_minimo"] is not None else None,
                "max": float(h["precio_maximo"]) if h["precio_maximo"] is not None else None,
            })

        # Mapeo de Nombres amigables de Plazas
        NOMBRES_PLAZAS = {
            "GRANADA": {"nombre": "Granada (Meta)", "subtitulo": "SubaGranada / Sugameta", "distancia_km": 68, "horas_viaje": 1.5, "desbaste_pct": 2.5, "flete_cab": 35000},
            "GUAMAL": {"nombre": "Guamal (Meta)", "subtitulo": "Sugameta Guamal", "distancia_km": 115, "horas_viaje": 2.3, "desbaste_pct": 3.5, "flete_cab": 45000},
            "SAN_MARTIN": {"nombre": "San Martín (Meta)", "subtitulo": "Sugameta San Martín", "distancia_km": 95, "horas_viaje": 2.0, "desbaste_pct": 3.0, "flete_cab": 42000},
            "PUERTO_LOPEZ": {"nombre": "Puerto López (Meta)", "subtitulo": "Suballanos", "distancia_km": 215, "horas_viaje": 4.5, "desbaste_pct": 5.5, "flete_cab": 70000},
            "CATAMA": {"nombre": "Villavicencio (Catama)", "subtitulo": "Subagaucho Catama", "distancia_km": 145, "horas_viaje": 3.2, "desbaste_pct": 4.5, "flete_cab": 60000},
            "YOPAL": {"nombre": "Yopal (Casanare)", "subtitulo": "Subacasanare", "distancia_km": 395, "horas_viaje": 7.5, "desbaste_pct": 7.0, "flete_cab": 110000},
            "BOGOTA": {"nombre": "Bogotá (Guadalupe)", "subtitulo": "Frigoríficos de Bogotá", "distancia_km": 240, "horas_viaje": 6.5, "desbaste_pct": 7.5, "flete_cab": 135000},
            "PROMEDIO_NACIONAL": {"nombre": "Promedio Nacional", "subtitulo": "FEDEGÁN Consolidado", "distancia_km": 0, "horas_viaje": 0, "desbaste_pct": 0, "flete_cab": 0},
        }

        # Organizar subastas por plaza con indicadores de variación y tendencia
        subastas_dict: dict[str, dict[str, Any]] = {}
        for row in filas:
            pz = row["plaza"]
            if pz in ("META_REGIONAL", "COLOMBIA", "ARIARI_LOCAL"):
                continue
            if pz not in subastas_dict:
                meta_pz = NOMBRES_PLAZAS.get(pz, {"nombre": pz, "subtitulo": "Subasta Regional", "distancia_km": 100, "horas_viaje": 2.5, "desbaste_pct": 4.0, "flete_cab": 50000})
                subastas_dict[pz] = {
                    "plaza_key": pz,
                    "nombre": meta_pz["nombre"],
                    "subtitulo": meta_pz["subtitulo"],
                    "distancia_km": meta_pz["distancia_km"],
                    "horas_viaje": meta_pz["horas_viaje"],
                    "desbaste_pct": meta_pz["desbaste_pct"],
                    "flete_cab": meta_pz["flete_cab"],
                    "fecha_actualizacion": row["fecha"],
                    "productos": {}
                }

            if str(row["fecha"]) > str(subastas_dict[pz]["fecha_actualizacion"]):
                subastas_dict[pz]["fecha_actualizacion"] = row["fecha"]
            subastas_dict[pz]["es_referencia"] = subastas_dict[pz].get("es_referencia", True) and row["es_referencia"]

            precio_act = float(row["precio_promedio"])
            precio_ant = float(row["precio_anterior"]) if row.get("precio_anterior") is not None else None
            if precio_ant is not None and precio_ant > 0:
                var_pesos = round(precio_act - precio_ant, 1)
                var_pct = round((var_pesos / precio_ant) * 100, 2)
                if var_pesos > 0:
                    tendencia = "SUBIENDO"
                elif var_pesos < 0:
                    tendencia = "BAJANDO"
                else:
                    tendencia = "ESTABLE"
            else:
                var_pesos = 0.0
                var_pct = 0.0
                tendencia = "ESTABLE"

            subastas_dict[pz]["productos"][row["producto"]] = {
                "precio_promedio": precio_act,
                "precio_maximo": float(row["precio_maximo"]) if row.get("precio_maximo") is not None else None,
                "precio_minimo": float(row["precio_minimo"]) if row.get("precio_minimo") is not None else None,
                "unidad": row["unidad"],
                "fuente": row["fuente"],
                "notas": row["notas"],
                "fecha": row["fecha"],
                "es_referencia": row["es_referencia"],
                "precio_anterior": precio_ant,
                "fecha_anterior": row.get("fecha_anterior"),
                "variacion_pesos": var_pesos,
                "variacion_pct": var_pct,
                "tendencia": tendencia,
                "historico_semanal": historial_series.get(pz, {}).get(row["producto"], [])
            }

        # Comparativa estructurada por categoría zootécnica
        CATEGORIAS_COMPARATIVA = ["MACHO_GORDO", "MACHO_LEVANTE", "TERNERO_DESTETO", "HEMBRA_LEVANTE", "VACA_GORDA"]
        comparativa_por_categoria: dict[str, list[dict[str, Any]]] = {}

        for cat in CATEGORIAS_COMPARATIVA:
            granada_info = subastas_dict.get("GRANADA", {}).get("productos", {}).get(cat)
            granada_pr = granada_info["precio_promedio"] if granada_info else None
            nal_info = subastas_dict.get("PROMEDIO_NACIONAL", {}).get("productos", {}).get(cat)
            nal_pr = nal_info["precio_promedio"] if nal_info else None

            items_cat = []
            for pz_key, pz_data in subastas_dict.items():
                p_data = pz_data["productos"].get(cat)
                if not p_data:
                    continue
                pr_actual = p_data["precio_promedio"]
                diff_granada = round(pr_actual - granada_pr, 1) if granada_pr is not None else 0.0
                diff_nal = round(pr_actual - nal_pr, 1) if nal_pr is not None else 0.0

                items_cat.append({
                    "plaza_key": pz_key,
                    "nombre": pz_data["nombre"],
                    "subtitulo": pz_data["subtitulo"],
                    "distancia_km": pz_data["distancia_km"],
                    "horas_viaje": pz_data["horas_viaje"],
                    "desbaste_pct": pz_data["desbaste_pct"],
                    "flete_cab": pz_data["flete_cab"],
                    "precio_promedio": pr_actual,
                    "precio": pr_actual,
                    "precio_anterior": p_data.get("precio_anterior"),
                    "es_referencia": p_data["es_referencia"],
                    "precio_minimo": p_data["precio_minimo"],
                    "precio_maximo": p_data["precio_maximo"],
                    "variacion_pesos": p_data["variacion_pesos"],
                    "variacion_pct": p_data["variacion_pct"],
                    "tendencia": p_data["tendencia"],
                    "diff_granada": diff_granada,
                    "diff_nacional": diff_nal,
                    "historico_semanal": p_data.get("historico_semanal", [])
                })

            items_cat.sort(key=lambda x: x["precio_promedio"], reverse=True)
            if items_cat:
                items_cat[0]["es_mejor_precio"] = True
            comparativa_por_categoria[cat] = items_cat

        # Resumen ejecutivo de tendencias de mercado
        resumen_tendencias: dict[str, Any] = {}
        for cat in CATEGORIAS_COMPARATIVA:
            items_cat = comparativa_por_categoria.get(cat, [])
            if not items_cat:
                continue
            precios = [x["precio_promedio"] for x in items_cat if x["plaza_key"] != "PROMEDIO_NACIONAL"]
            precios_ant = [
                (x["precio_promedio"] - x["variacion_pesos"])
                for x in items_cat
                if x["plaza_key"] != "PROMEDIO_NACIONAL" and x.get("precio_anterior") is not None
            ]
            prom_act = round(sum(precios) / len(precios), 1) if precios else 0.0
            prom_ant = round(sum(precios_ant) / len(precios_ant), 1) if precios_ant else prom_act
            v_pesos = round(prom_act - prom_ant, 1)
            v_pct = round((v_pesos / prom_ant) * 100, 2) if prom_ant > 0 else 0.0
            tend = "SUBIENDO" if v_pesos > 0 else ("BAJANDO" if v_pesos < 0 else "ESTABLE")
            top_plz = items_cat[0]
            granada_item = next((x for x in items_cat if x["plaza_key"] == "GRANADA"), None)

            resumen_tendencias[cat] = {
                "hay_comparacion": bool(precios_ant),
                "promedio_mercado": prom_act,
                "promedio_anterior": prom_ant,
                "variacion_pesos": v_pesos,
                "variacion_pct": v_pct,
                "tendencia": tend,
                "plaza_top": top_plz["nombre"],
                "precio_top": top_plz["precio_promedio"],
                "precio_granada": granada_item["precio_promedio"] if granada_item else None,
                "variacion_granada_pct": granada_item["variacion_pct"] if granada_item else 0.0,
                "variacion_granada_pesos": granada_item["variacion_pesos"] if granada_item else 0.0,
            }

        # Mensaje interpretativo sintetizado para toma de decisiones (con los datos reales de la tabla)
        mg_tend = resumen_tendencias.get("MACHO_GORDO", {})
        mg_items = comparativa_por_categoria.get("MACHO_GORDO", [])
        mg_top = next((x for x in mg_items if x["plaza_key"] not in ("PROMEDIO_NACIONAL",)), None)
        if mg_tend.get("hay_comparacion"):
            tend_txt = {"SUBIENDO": "ALCISTA", "BAJANDO": "BAJISTA"}.get(mg_tend.get("tendencia"), "ESTABLE")
            signo = "+" if mg_tend.get("variacion_pct", 0) > 0 else ""
            texto_interpretativo = f"📈 Macho Gordo con tendencia {tend_txt} ({signo}{mg_tend.get('variacion_pct', 0)}% vs la cotización anterior). "
        else:
            texto_interpretativo = "Macho Gordo: aún no hay dos cotizaciones reales seguidas para calcular la tendencia. "
        if mg_top:
            texto_interpretativo += f"Mejor precio: {mg_top['nombre']} (${mg_top['precio_promedio']:,.0f}/kg)".replace(",", ".")
            if mg_tend.get("precio_granada"):
                texto_interpretativo += f"; Granada ${mg_tend['precio_granada']:,.0f}/kg".replace(",", ".")
            texto_interpretativo += "."
        resumen_tendencias["mensaje_interpretativo"] = texto_interpretativo

        # Precio real de leche liquidado en la finca (desde finanzas)
        row_leche_finca = None
        try:
            row_leche_finca = self.query_one("""
                SELECT SUM(monto) as total_monto, SUM(litros) as total_litros
                FROM finanzas WHERE categoria = 'VENTA_LECHE' AND litros > 0
            """)
        except Exception:
            pass
        precio_leche_finca = None
        if row_leche_finca and row_leche_finca["total_litros"] and row_leche_finca["total_litros"] > 0:
            precio_leche_finca = round(row_leche_finca["total_monto"] / row_leche_finca["total_litros"], 1)

        # Insumos y Leche
        leche_items = []
        insumos_items = []
        macho_gordo_granada = subastas_dict.get("GRANADA", {}).get("productos", {}).get("MACHO_GORDO", {}).get("precio_promedio", 8450.0)

        for row in filas:
            pz = row["plaza"]
            prod = row["producto"]
            p_act = float(row["precio_promedio"])
            p_ant = float(row["precio_anterior"]) if row.get("precio_anterior") is not None else None
            v_pesos = round(p_act - p_ant, 1) if p_ant else 0.0
            v_pct = round((v_pesos / p_ant) * 100, 2) if p_ant and p_ant > 0 else 0.0
            tend = "SUBIENDO" if v_pesos > 0 else ("BAJANDO" if v_pesos < 0 else "ESTABLE")

            if "LECHE" in prod:
                leche_items.append({
                    "codigo": prod,
                    "nombre": row["notas"] or prod,
                    "precio": p_act,
                    "precio_anterior": p_ant,
                    "variacion_pesos": v_pesos,
                    "variacion_pct": v_pct,
                    "tendencia": tend,
                    "unidad": row["unidad"],
                    "fuente": row["fuente"],
                    "fecha": row["fecha"],
                    "es_referencia": row["es_referencia"],
                    "historico_semanal": historial_series.get(pz, {}).get(prod, [])
                })
            elif pz == "ARIARI_LOCAL" or prod == "DOLAR_TRM":
                kg_novillo_req = round(p_act / macho_gordo_granada, 1) if macho_gordo_granada > 0 else 0
                insumos_items.append({
                    "codigo": prod,
                    "nombre": row["notas"] or prod,
                    "precio": p_act,
                    "precio_anterior": p_ant,
                    "variacion_pesos": v_pesos,
                    "variacion_pct": v_pct,
                    "tendencia": tend,
                    "unidad": row["unidad"],
                    "fuente": row["fuente"],
                    "fecha": row["fecha"],
                    "es_referencia": row["es_referencia"],
                    "kg_novillo_equivalentes": kg_novillo_req,
                    "historico_semanal": historial_series.get(pz, {}).get(prod, [])
                })

        max_fecha = max((r["fecha"] for r in filas), default=date.today().isoformat())
        # ¿Ningún precio de subasta/leche/insumo es real? (la TRM no cuenta: es solo el dólar)
        es_datos_referencia = all(r["es_referencia"] for r in filas if r["producto"] != "DOLAR_TRM")
        try:
            row_max = self.query_one("SELECT MAX(fecha) AS mf FROM precios_mercado")
            fecha_ultimo_dato = (row_max["mf"] if row_max else None) or None
        except Exception:
            fecha_ultimo_dato = max_fecha if filas else None
        trm_row = next((r for r in filas if r["producto"] == "DOLAR_TRM"), None)
        es_auto = bool(trm_row and not trm_row["es_referencia"])
        trm_actual = float(trm_row["precio_promedio"]) if trm_row else None
        trm_ant = float(trm_row["precio_anterior"]) if trm_row and trm_row.get("precio_anterior") is not None else None
        trm_var_pct = round(((trm_actual - trm_ant) / trm_ant) * 100, 2) if trm_actual and trm_ant and trm_ant > 0 else 0.0
        trm_tend = "SUBIENDO" if trm_actual and trm_ant and trm_actual > trm_ant else ("BAJANDO" if trm_actual and trm_ant and trm_actual < trm_ant else "ESTABLE")

        return {
            "fecha_consulta": date.today().isoformat(),
            "ultima_actualizacion": max_fecha,
            "es_datos_referencia": es_datos_referencia,
            "fecha_ultimo_dato": fecha_ultimo_dato,
            "actualizacion_automatica": es_auto,
            "trm_actual": trm_actual,
            "trm_anterior": trm_ant,
            "trm_variacion_pct": trm_var_pct,
            "trm_tendencia": trm_tend,
            "trm_fecha": trm_row["fecha"] if trm_row else None,
            "ubicacion_finca": "Mesetas, Meta (Región Ariari)",
            "subastas": list(subastas_dict.values()),
            "comparativa_por_categoria": comparativa_por_categoria,
            "resumen_tendencias": resumen_tendencias,
            "leche": {
                "precio_finca_real": precio_leche_finca,
                "referencias": leche_items
            },
            "insumos": insumos_items,
            "macho_gordo_referencia_ariari": macho_gordo_granada,
            "fuentes_oficiales": [
                {"nombre": "FEDEGÁN", "descripcion": "Boletín semanal oficial de precios de subastas ganaderas por regiones"},
                {"nombre": "DANE (SIPSA)", "descripcion": "Sistema de Información de Precios y Abastecimiento del Sector Agropecuario"},
                {"nombre": "Operadores de Subastas (Sugameta / Subagaucho)", "descripcion": "Boletines oficiales de remate en Granada, Guamal, Catama y San Martín"},
                {"nombre": "MinAgricultura (USP)", "descripcion": "Unidad de Seguimiento de Precios de Leche (precios mínimos y promedios Región 2)"},
                {"nombre": "Banco de la República", "descripcion": "Tasa de Cambio Representativa del Mercado (TRM oficial)"}
            ]
        }

    _ETIQUETAS_PLAZA_MERCADO = {
        "BOGOTA": "Bogotá · Frig. Guadalupe",
        "GRANADA": "Granada (Meta)",
        "GUAMAL": "Guamal (Meta)",
        "SAN_MARTIN": "San Martín (Meta)",
        "PUERTO_LOPEZ": "Puerto López (Meta)",
        "CATAMA": "Villavicencio (Catama)",
        "YOPAL": "Yopal (Casanare)",
        "PROMEDIO_NACIONAL": "Promedio Nacional",
    }

    def precio_referencia_hoy(self, plaza: str = "BOGOTA", producto: str = "MACHO_GORDO") -> Optional[dict[str, Any]]:
        """Precio para la tarjeta del Tablero (y la valoración de la ficha).

        Si alguien anotó un precio real (MANUAL) del producto en cualquier plaza,
        se usa el más reciente de esos; si no, el valor de referencia de ``plaza``.
        La variación compara contra el precio real anterior de la misma plaza.
        """
        self.sembrar_precios_mercado_iniciales()
        filas = [dict(r) for r in self.query(
            "SELECT plaza, fecha, precio_promedio, fuente FROM precios_mercado "
            "WHERE producto = ? ORDER BY fecha DESC, id DESC",
            (producto,),
        )]
        reales = [r for r in filas if self._precio_mercado_es_real(r["fuente"], producto)]
        if reales:
            actual = reales[0]
            previas = [r for r in reales[1:] if r["plaza"] == actual["plaza"]]
            anterior = previas[0] if previas else None
        else:
            actual = next((r for r in filas if r["plaza"] == plaza), None)
            anterior = None
        if not actual:
            return None
        precio = float(actual["precio_promedio"])
        precio_ant = float(anterior["precio_promedio"]) if anterior else None
        variacion_pct = round((precio - precio_ant) / precio_ant * 100, 2) if precio_ant else 0.0
        pz = actual["plaza"]
        return {
            "plaza": pz,
            "plaza_label": self._ETIQUETAS_PLAZA_MERCADO.get(pz, pz.replace("_", " ").title()),
            "producto": producto,
            "producto_label": "Macho Gordo (400+ kg)",
            "precio": precio,
            "variacion_pct": variacion_pct,
            "hay_comparacion": precio_ant is not None,
            "es_referencia": not reales,
            "fecha": actual["fecha"],
        }

    # ------------------------------------------------------------------ #
    # Catálogo y Evaluación de Inseminadores
    # ------------------------------------------------------------------ #
    def sincronizar_usuarios_sistema(self) -> int:
        """Asegura que todos los usuarios de users.json existan en el catálogo de inseminadores/técnicos."""
        insertados = 0
        ahora = datetime.now().isoformat(timespec="seconds")
        users_file = os.environ.get("USERS_FILE")
        if not users_file:
            for cand in ("data/users.json", "/app/data/users.json", "src/server/users.json"):
                if os.path.exists(cand):
                    users_file = cand
                    break
        if users_file and os.path.exists(users_file):
            try:
                with open(users_file, "r", encoding="utf-8") as f:
                    u_list = json.load(f)
                if isinstance(u_list, list):
                    for u in u_list:
                        raw_nom = (u.get("nombre") or "").strip()
                        uid = u.get("user_id")
                        if not raw_nom:
                            continue
                        nom = raw_nom.title() if (raw_nom.isupper() and len(raw_nom) > 1) else raw_nom
                        existente = self.query_one("SELECT id, nombre FROM inseminadores WHERE UPPER(nombre) = UPPER(?)", (nom,))
                        if existente:
                            self.conn.execute(
                                "UPDATE inseminadores SET nombre = ?, es_usuario_sistema = 1, user_id = COALESCE(?, user_id), activo = 1 WHERE id = ?",
                                (nom, uid, existente["id"])
                            )
                        else:
                            self.conn.execute(
                                "INSERT INTO inseminadores (nombre, es_usuario_sistema, user_id, activo, creado_en) VALUES (?, 1, ?, 1, ?)",
                                (nom, uid, ahora)
                            )
                            insertados += 1
                    self.conn.commit()
            except Exception as e:
                logger.error("Error sincronizando usuarios con inseminadores: %s", e)
        return insertados

    def migrar_responsables_historicos_sg(self) -> dict[str, int]:
        """Actualiza los códigos históricos de SG (01 -> Jaime, 02 -> Sebas, 03/04 -> Histórico)
        en servicios, diagnosticos_gestacion e inseminadores, y sincroniza los usuarios del sistema."""
        cambios = {"servicios": 0, "diagnosticos": 0, "inseminadores": 0}
        try:
            ahora = datetime.now().isoformat(timespec="seconds")
            mapeo = MAPEO_TECNICOS_SG
            # 1. Actualizar servicios
            for cod, nom in mapeo.items():
                cur = self.conn.execute(
                    "UPDATE servicios SET inseminador = ? WHERE TRIM(inseminador) = ?",
                    (nom, cod)
                )
                cambios["servicios"] += cur.rowcount

            # 2. Actualizar diagnósticos de gestación
            for cod, nom in mapeo.items():
                cur = self.conn.execute(
                    "UPDATE diagnosticos_gestacion SET responsable = ? WHERE TRIM(responsable) = ?",
                    (nom, cod)
                )
                cambios["diagnosticos"] += cur.rowcount

            # 3. Actualizar / sembrar catálogo de inseminadores
            for cod, nom in [("01", "Jaime"), ("02", "Sebas"), ("03", "Histórico (03)"), ("04", "Histórico (04)")]:
                es_user = 1 if cod in ("01", "02") else 0
                uid = 1 if cod == "01" else (3 if cod == "02" else None)
                existente_cod = self.query_one("SELECT id FROM inseminadores WHERE nombre = ?", (cod,))
                existente_nom = self.query_one("SELECT id FROM inseminadores WHERE UPPER(nombre) = UPPER(?)", (nom,))
                if existente_cod and not existente_nom:
                    self.conn.execute(
                        "UPDATE inseminadores SET nombre = ?, es_usuario_sistema = ?, user_id = ?, activo = 1 WHERE id = ?",
                        (nom, es_user, uid, existente_cod["id"])
                    )
                    cambios["inseminadores"] += 1
                elif not existente_nom:
                    self.conn.execute(
                        "INSERT INTO inseminadores (nombre, es_usuario_sistema, user_id, activo, creado_en) VALUES (?, ?, ?, 1, ?)",
                        (nom, es_user, uid, ahora)
                    )
                    cambios["inseminadores"] += 1
                elif existente_cod and existente_nom and existente_cod["id"] != existente_nom["id"]:
                    self.conn.execute("DELETE FROM inseminadores WHERE id = ?", (existente_cod["id"],))

            # Eliminar remanentes numéricos viejos que hayan quedado en el catálogo
            self.conn.execute("DELETE FROM inseminadores WHERE nombre IN ('01', '02', '03', '04', '1', '2', '3', '4')")

            # 4. Asegurar que todos los usuarios de users.json queden en inseminadores
            self.sincronizar_usuarios_sistema()
            self.conn.commit()
        except Exception as e:
            logger.error("Error migrando responsables históricos SG: %s", e, exc_info=True)
        return cambios

    def sembrar_inseminadores_iniciales(self) -> int:
        """Puebla inseminadores a partir de servicios históricos y users.json si la tabla está vacía."""
        self.migrar_responsables_historicos_sg()
        try:
            n = self.query_one("SELECT COUNT(*) AS c FROM inseminadores")["c"]
            if n > 0:
                return 0
            insertados = 0
            ahora = datetime.now().isoformat(timespec="seconds")
            # 1. Nombres únicos de servicios
            filas = self.query("""
                SELECT DISTINCT TRIM(inseminador) AS nom
                FROM servicios
                WHERE inseminador IS NOT NULL AND TRIM(inseminador) != ''
                ORDER BY nom
            """)
            for f in filas:
                nom = f["nom"]
                if nom:
                    try:
                        self.conn.execute(
                            "INSERT OR IGNORE INTO inseminadores (nombre, creado_en) VALUES (?, ?)",
                            (nom, ahora)
                        )
                        insertados += 1
                    except Exception:
                        pass
            # 2. Usuarios del sistema
            self.sincronizar_usuarios_sistema()
            self.conn.commit()
            return insertados
        except Exception as e:
            logger.debug("Error sembrando inseminadores: %s", e)
            return 0

    def listar_inseminadores(self, solo_activos: bool = True) -> list[dict[str, Any]]:
        """Lista los inseminadores ordenados por nombre."""
        self.sembrar_inseminadores_iniciales()
        if solo_activos:
            filas = self.query("SELECT * FROM inseminadores WHERE activo = 1 ORDER BY nombre ASC")
        else:
            filas = self.query("SELECT * FROM inseminadores ORDER BY nombre ASC")
        return [dict(f) for f in filas]

    def registrar_inseminador(
        self,
        nombre: str,
        telefono: Optional[str] = None,
        es_usuario_sistema: bool = False,
        user_id: Optional[int] = None,
        notas: Optional[str] = None,
    ) -> int:
        """Registra o reactiva un técnico en el catálogo de inseminadores."""
        nombre_limpio = (nombre or "").strip()
        if not nombre_limpio:
            raise ValueError("El nombre del inseminador no puede estar vacío.")
        ahora = datetime.now().isoformat(timespec="seconds")
        existente = self.query_one(
            "SELECT id, activo FROM inseminadores WHERE UPPER(nombre) = UPPER(?) LIMIT 1",
            (nombre_limpio,)
        )
        if existente:
            self.conn.execute(
                """UPDATE inseminadores
                   SET activo = 1,
                       telefono = COALESCE(?, telefono),
                       notas = COALESCE(?, notas),
                       es_usuario_sistema = CASE WHEN ? THEN 1 ELSE es_usuario_sistema END,
                       user_id = COALESCE(?, user_id)
                   WHERE id = ?""",
                (telefono, notas, es_usuario_sistema, user_id, existente["id"])
            )
            self.conn.commit()
            return existente["id"]
        return self.insert("inseminadores", dict(
            nombre=nombre_limpio,
            telefono=telefono,
            es_usuario_sistema=1 if es_usuario_sistema else 0,
            user_id=user_id,
            activo=1,
            notas=notas,
            creado_en=ahora,
        ))

    def evaluar_inseminadores(self, desde: Optional[str] = None) -> list[dict[str, Any]]:
        """Efectividad de cada inseminador: servicios, preñadas, vacías, tasa de
        concepción % y servicios por concepción (S/C).

        Cada servicio cuenta una sola vez con su resultado real
        (``resultados_servicios``): confirmado por palpación, por un parto
        255-305 días después o fallido porque la vaca se volvió a servir sin
        parir. Antes se tomaba el primer diagnóstico después del servicio, y
        si la vaca se servía dos veces antes de palparla, la preñez se le
        contaba a los dos servicios. Con ``desde`` solo cuentan los servicios
        de esa fecha en adelante. El nombre se agrupa sin importar mayúsculas."""
        self.sembrar_inseminadores_iniciales()
        cat_map = {ic["nombre"].upper(): ic for ic in self.listar_inseminadores(solo_activos=False)}
        servs = self.resultados_servicios()
        # Si el servicio aún no tiene resultado (p. ej. eco positiva antes del
        # día 50, que es provisional), vale el primer diagnóstico después del
        # servicio y antes del siguiente servicio de esa vaca.
        diags: dict = {}
        for dg in self.query("SELECT vaca_id, fecha, resultado FROM diagnosticos_gestacion "
                             "WHERE vaca_id IS NOT NULL AND fecha IS NOT NULL ORDER BY fecha, id"):
            diags.setdefault(dg["vaca_id"], []).append((iso(dg["fecha"]) or "", (dg["resultado"] or "").upper()))
        sig_serv: dict = {}
        por_vaca: dict = {}
        for sv in servs:
            por_vaca.setdefault(sv["vaca_id"], []).append(sv)
        for lista in por_vaca.values():
            lista.sort(key=lambda x: x["fecha"])
            for a, b in zip(lista, lista[1:], strict=False):
                sig_serv[id(a)] = b["fecha"]
        grupos: dict[str, dict] = {}
        for sv in servs:
            nom = (sv.get("inseminador") or "").strip()
            if not nom or (desde and sv["fecha"] < desde):
                continue
            if sv["resultado"] is None:
                tope = sig_serv.get(id(sv))
                for f_dg, res in diags.get(sv["vaca_id"], []):
                    if f_dg >= sv["fecha"] and (tope is None or f_dg < tope):
                        if res in ("PREÑADA", "PRENADA", "P"):
                            sv = {**sv, "resultado": "PRENADA"}
                        elif res in ("VACIA", "VACÍA", "V"):
                            sv = {**sv, "resultado": "VACIA"}
                        break
            g = grupos.setdefault(nom.upper(), {"nombres": {}, "total_servicios": 0, "diagnosticados": 0,
                                                "prenadas": 0, "vacias": 0, "dudosas": 0,
                                                "primer_servicio": None, "ultimo_servicio": None})
            g["nombres"][nom] = g["nombres"].get(nom, 0) + 1
            g["total_servicios"] += 1
            if sv["resultado"] == "PRENADA":
                g["prenadas"] += 1
                g["diagnosticados"] += 1
            elif sv["resultado"] == "VACIA":
                g["vacias"] += 1
                g["diagnosticados"] += 1
            f = sv["fecha"]
            g["primer_servicio"] = min(g["primer_servicio"] or f, f)
            g["ultimo_servicio"] = max(g["ultimo_servicio"] or f, f)
        filas = []
        for clave, g in grupos.items():
            # El nombre del catálogo manda; si no, la forma más escrita.
            nombre = (cat_map.get(clave) or {}).get("nombre") or max(g["nombres"].items(), key=lambda x: x[1])[0]
            filas.append({**g, "nombre": nombre})
        filas.sort(key=lambda f: (-f["total_servicios"], -f["prenadas"]))
        resultado = []
        nombres_vistos = set()
        for f in filas:
            nom = f["nombre"]
            nombres_vistos.add(nom.upper())
            tot = int(f["total_servicios"] or 0)
            diag = int(f["diagnosticados"] or 0)
            pren = int(f["prenadas"] or 0)
            vac = int(f["vacias"] or 0)
            dud = int(f["dudosas"] or 0)
            tasa_concepcion = round((pren / diag) * 100, 1) if diag > 0 else None
            sc = round(diag / pren, 2) if pren > 0 else None
            # Semáforo zootécnico oficial
            if tasa_concepcion is None:
                semaforo = "gris"
                estado_label = "Sin diagnósticos suficientes"
            elif tasa_concepcion >= 55.0:
                semaforo = "verde"
                estado_label = "Excelente efectividad (≥55%)"
            elif tasa_concepcion >= 45.0:
                semaforo = "amarillo"
                estado_label = "Normal / Aceptable (45-54%)"
            else:
                semaforo = "rojo"
                estado_label = "Baja concepción (<45%, revisar técnica)"

            ic_info = cat_map.get(nom.upper()) or {}
            resultado.append({
                "nombre": nom,
                "inseminador": nom,
                "es_usuario_sistema": bool(ic_info.get("es_usuario_sistema")),
                "telefono": ic_info.get("telefono"),
                "total_servicios": tot,
                "total_ias": tot,
                "diagnosticados": diag,
                "diagnosticadas": diag,
                "prenadas": pren,
                "vacias": vac,
                "dudosas": dud,
                "pendientes_diagnostico": max(0, tot - diag),
                "tasa_concepcion_pct": tasa_concepcion,
                "servicios_por_concepcion": sc,
                "semaforo": semaforo.upper(),
                "estado_label": estado_label,
                "primer_servicio": f["primer_servicio"],
                "ultimo_servicio": f["ultimo_servicio"],
            })

        # Incluir técnicos activos del catálogo que aún no tengan servicios
        insem_cat = self.listar_inseminadores(solo_activos=True)
        for ic in insem_cat:
            nom_c = ic["nombre"]
            if nom_c.upper() not in nombres_vistos:
                resultado.append({
                    "nombre": nom_c,
                    "inseminador": nom_c,
                    "es_usuario_sistema": bool(ic.get("es_usuario_sistema")),
                    "telefono": ic.get("telefono"),
                    "total_servicios": 0,
                    "total_ias": 0,
                    "diagnosticados": 0,
                    "diagnosticadas": 0,
                    "prenadas": 0,
                    "vacias": 0,
                    "dudosas": 0,
                    "pendientes_diagnostico": 0,
                    "tasa_concepcion_pct": None,
                    "servicios_por_concepcion": None,
                    "semaforo": "GRIS",
                    "estado_label": "Sin servicios registrados",
                    "primer_servicio": None,
                    "ultimo_servicio": None,
                })

        resultado.sort(key=lambda x: (not x.get("es_usuario_sistema", False), -x.get("total_servicios", 0), x.get("nombre", "")))
        return resultado

    # ------------------------------------------------------------------ #
    # Protocolos y Sincronizaciones IATF
    # ------------------------------------------------------------------ #
    def sembrar_protocolos_iatf_iniciales(self) -> int:
        """Puebla los protocolos IATF estándar de la industria si la tabla está vacía."""
        try:
            n = self.query_one("SELECT COUNT(*) AS c FROM protocolos_iatf")["c"]
            if n > 0:
                return 0
            insertados = 0
            for prot in PROTOCOLOS_IATF_DEFAULT:
                self.conn.execute(
                    """INSERT INTO protocolos_iatf (nombre, categoria, descripcion, duracion_dias, pasos_json, activo)
                       VALUES (?, ?, ?, ?, ?, 1)""",
                    (
                        prot["nombre"],
                        prot.get("categoria", "CARNE_DOBLE_PROPOSITO"),
                        prot.get("descripcion", ""),
                        prot.get("duracion_dias", 10),
                        json.dumps(prot.get("pasos", []), ensure_ascii=False),
                    )
                )
                insertados += 1
            self.conn.commit()
            return insertados
        except Exception as e:
            logger.debug("Error sembrando protocolos IATF: %s", e)
            return 0

    def listar_protocolos_iatf(self, categoria: Optional[str] = None) -> list[dict[str, Any]]:
        """Devuelve los protocolos IATF activos deserializados."""
        self.sembrar_protocolos_iatf_iniciales()
        if categoria:
            filas = self.query(
                "SELECT * FROM protocolos_iatf WHERE activo = 1 AND categoria = ? ORDER BY id ASC",
                (categoria,)
            )
        else:
            filas = self.query("SELECT * FROM protocolos_iatf WHERE activo = 1 ORDER BY id ASC")
        resultado = []
        for f in filas:
            d = dict(f)
            try:
                d["pasos"] = json.loads(d.get("pasos_json") or "[]")
            except Exception:
                d["pasos"] = []
            resultado.append(d)
        return resultado

    def obtener_protocolo_iatf(self, protocolo_id: int) -> Optional[dict[str, Any]]:
        """Obtiene un protocolo IATF por ID."""
        self.sembrar_protocolos_iatf_iniciales()
        f = self.query_one("SELECT * FROM protocolos_iatf WHERE id = ? LIMIT 1", (protocolo_id,))
        if not f:
            return None
        d = dict(f)
        try:
            d["pasos"] = json.loads(d.get("pasos_json") or "[]")
        except Exception:
            d["pasos"] = []
        return d

    def crear_lote_iatf(
        self,
        nombre: str,
        protocolo_id: int,
        fecha_inicio: str,
        animales_tags: list[str],
        toro_pajuela: Optional[str] = None,
        inseminador: Optional[str] = None,
        hora_iatf: str = "08:00",
        categoria: Optional[str] = None,
        notas: Optional[str] = None,
        creado_por: Optional[int] = None,
    ) -> int:
        """Crea un lote de sincronización IATF, vincula las hembras y programa las alertas de fármacos."""
        prot = self.obtener_protocolo_iatf(protocolo_id)
        if not prot:
            raise ValueError(f"Protocolo IATF con ID {protocolo_id} no encontrado.")
        if not animales_tags:
            raise ValueError("Debe incluir al menos un animal para iniciar el lote IATF.")

        fecha_ini_dt = date.fromisoformat(fecha_inicio)
        duracion = int(prot.get("duracion_dias", 10))
        fecha_iatf_dt = fecha_ini_dt + timedelta(days=duracion)
        fecha_iatf_str = fecha_iatf_dt.isoformat()
        ahora = datetime.now().isoformat(timespec="seconds")

        lote_id = self.insert("lotes_iatf", dict(
            nombre=nombre.strip(),
            protocolo_id=protocolo_id,
            protocolo_nombre=prot.get("nombre"),
            categoria=categoria or prot.get("categoria"),
            fecha_inicio=fecha_inicio,
            fecha_iatf=fecha_iatf_str,
            hora_iatf=hora_iatf or "08:00",
            toro_pajuela=toro_pajuela,
            inseminador=inseminador,
            estado="EN_CURSO",
            paso_actual=0,
            historial_pasos_json=json.dumps([], ensure_ascii=False),
            notas=notas,
            creado_en=ahora,
            creado_por=creado_por,
        ))

        # Insertar animales en lote_iatf_animales
        for t in animales_tags:
            tag_limpio = t.strip().upper()
            if not tag_limpio:
                continue
            aid = self.animal_id(tag_limpio)
            cc = None
            if aid:
                try:
                    row_cc = self.query_one(
                        "SELECT valor FROM condicion_corporal WHERE animal_id = ? ORDER BY fecha DESC, id DESC LIMIT 1",
                        (aid,)
                    )
                    if row_cc:
                        cc = float(row_cc["valor"])
                except Exception:
                    pass
            self.insert("lote_iatf_animales", dict(
                lote_id=lote_id,
                animal_id=aid,
                tag=tag_limpio,
                condicion_corporal=cc,
                toro_pajuela=toro_pajuela,
                inseminador=inseminador,
                estado_animal="SINCRONIZANDO",
            ))

        # Programar tareas en recordatorios_programados para cada paso de droga
        cant_vacas = len(animales_tags)
        pasos = prot.get("pasos", [])
        for p in pasos:
            dia_rel = int(p.get("dia_relativo", 0))
            f_paso = (fecha_ini_dt + timedelta(days=dia_rel)).isoformat()
            h_paso = p.get("hora_sugerida", "07:30") if dia_rel < duracion else hora_iatf
            nom_accion = p.get("accion", "Manejo IATF")
            msg = f"💊 IATF [{nombre.strip()}] (Día {dia_rel}): {nom_accion} a {cant_vacas} hembras"
            try:
                self.registrar_recordatorio(
                    mensaje=msg,
                    fecha_programada=f_paso,
                    hora=h_paso,
                    tipo_tarea="IATF",
                    prioridad="ALTA",
                    asignado_a=inseminador,
                )
            except Exception as e:
                logger.debug("Error registrando recordatorio IATF paso: %s", e)

        # Recordatorio ecográfico post-IATF (Día 35 post inseminación)
        try:
            f_eco = (fecha_iatf_dt + timedelta(days=35)).isoformat()
            msg_eco = f"📟 IATF [{nombre.strip()}]: Ecografía Gestacional (35 días post-servicio) a {cant_vacas} vacas"
            self.registrar_recordatorio(
                mensaje=msg_eco,
                fecha_programada=f_eco,
                hora="08:00",
                tipo_tarea="ECOGRAFIA",
                prioridad="ALTA",
                asignado_a=inseminador,
            )
        except Exception as e:
            logger.debug("Error registrando recordatorio eco IATF: %s", e)

        return lote_id

    def obtener_detalle_lote_iatf(self, lote_id: int) -> Optional[dict[str, Any]]:
        """Obtiene toda la información de un lote IATF, su historial de drogas y el estado de sus vacas."""
        lote = self.query_one("SELECT * FROM lotes_iatf WHERE id = ? LIMIT 1", (lote_id,))
        if not lote:
            return None
        d = dict(lote)
        try:
            d["historial_pasos"] = json.loads(d.get("historial_pasos_json") or "[]")
        except Exception:
            d["historial_pasos"] = []

        prot = self.obtener_protocolo_iatf(d["protocolo_id"]) if d.get("protocolo_id") else None
        d["protocolo"] = prot

        # Animales del lote con diagnóstico cruzado si ya hubo chequeo
        animales = self.query("""
            SELECT lia.*,
                   (
                       SELECT dg.resultado
                       FROM diagnosticos_gestacion dg
                       JOIN servicios s ON s.id = lia.servicio_id
                       WHERE dg.vaca_id = s.vaca_id AND dg.fecha >= s.fecha
                       ORDER BY dg.fecha ASC LIMIT 1
                   ) AS diag_actual,
                   (
                       SELECT dg.fecha
                       FROM diagnosticos_gestacion dg
                       JOIN servicios s ON s.id = lia.servicio_id
                       WHERE dg.vaca_id = s.vaca_id AND dg.fecha >= s.fecha
                       ORDER BY dg.fecha ASC LIMIT 1
                   ) AS diag_fecha
            FROM lote_iatf_animales lia
            WHERE lia.lote_id = ?
            ORDER BY lia.tag ASC
        """, (lote_id,))

        lista_anim = []
        tot_sinc = len(animales)
        tot_insem = 0
        tot_excl = 0
        tot_pren = 0
        tot_vac = 0

        for a in animales:
            ad = dict(a)
            st = ad.get("estado_animal")
            diag = ad.get("diag_actual") or ad.get("resultado_diagnostico")
            if st == "EXCLUIDA":
                tot_excl += 1
            elif st == "INSEMINADA":
                tot_insem += 1
            if diag in ("PREÑADA", "PRENADA", "P"):
                tot_pren += 1
                ad["estado_animal"] = "PREÑADA"
            elif diag in ("VACÍA", "VACIA", "V"):
                tot_vac += 1
                ad["estado_animal"] = "VACIA"
            lista_anim.append(ad)

        diag_total = tot_pren + tot_vac
        tasa_pren = round((tot_pren / diag_total) * 100, 1) if diag_total > 0 else None

        d["animales"] = lista_anim
        d["animales_activos"] = tot_sinc - tot_excl
        d["resumen"] = {
            "sincronizadas": tot_sinc,
            "inseminadas": tot_insem,
            "excluidas": tot_excl,
            "prenadas": tot_pren,
            "vacias": tot_vac,
            "pendientes_diagnostico": max(0, tot_insem - diag_total),
            "tasa_prenez_pct": tasa_pren,
        }
        return d

    def listar_lotes_iatf(self, estado: Optional[str] = None) -> list[dict[str, Any]]:
        """Lista todos los lotes IATF ordenados cronológicamente."""
        self.sembrar_protocolos_iatf_iniciales()
        if estado:
            filas = self.query("SELECT id FROM lotes_iatf WHERE estado = ? ORDER BY fecha_inicio DESC, id DESC", (estado,))
        else:
            filas = self.query("SELECT id FROM lotes_iatf ORDER BY fecha_inicio DESC, id DESC")
        res = []
        for f in filas:
            det = self.obtener_detalle_lote_iatf(f["id"])
            if det:
                res.append(det)
        return res

    def registrar_avance_paso_iatf(
        self,
        lote_id: int,
        paso_index: int,
        producto_aplicado: Optional[str] = None,
        dosis: Optional[str] = None,
        marca: Optional[str] = None,
        realizado_por: Optional[str] = None,
        notas: Optional[str] = None,
    ) -> bool:
        """Registra la aplicación de la droga o manejo correspondiente al paso indicado del lote."""
        lote = self.query_one("SELECT * FROM lotes_iatf WHERE id = ? LIMIT 1", (lote_id,))
        if not lote:
            return False
        lote_d = dict(lote)
        historial = []
        try:
            historial = json.loads(lote_d.get("historial_pasos_json") or "[]")
        except Exception:
            historial = []

        registro_paso = {
            "paso": paso_index,
            "fecha": date.today().isoformat(),
            "hora": datetime.now().strftime("%H:%M"),
            "producto": producto_aplicado,
            "dosis": dosis,
            "marca": marca,
            "realizado_por": realizado_por,
            "notas": notas,
        }
        historial.append(registro_paso)
        nuevo_paso = max(int(lote_d.get("paso_actual") or 0), paso_index + 1)
        self.conn.execute(
            """UPDATE lotes_iatf
               SET paso_actual = ?,
                   historial_pasos_json = ?
               WHERE id = ?""",
            (nuevo_paso, json.dumps(historial, ensure_ascii=False), lote_id)
        )
        self.conn.commit()
        return True

    def excluir_animal_lote_iatf(self, lote_id: int, tag: str, motivo: str) -> bool:
        """Marca una hembra como excluida del lote IATF (ej. perdió dispositivo o baja condición)."""
        tag_u = (tag or "").strip().upper()
        self.conn.execute(
            """UPDATE lote_iatf_animales
               SET estado_animal = 'EXCLUIDA',
                   motivo_exclusion = ?
               WHERE lote_id = ? AND UPPER(tag) = ?""",
            (motivo, lote_id, tag_u)
        )
        self.conn.commit()
        return True

    def ejecutar_inseminacion_lote_iatf(
        self,
        lote_id: int,
        toro_pajuela: Optional[str] = None,
        inseminador: Optional[str] = None,
        fecha: Optional[str] = None,
        hora: Optional[str] = None,
    ) -> dict[str, Any]:
        """Dispara masivamente los servicios de las vacas activas del lote IATF,
        descuenta pajuelas en inventario y actualiza el lote a IATF_REALIZADA."""
        lote = self.query_one("SELECT * FROM lotes_iatf WHERE id = ? LIMIT 1", (lote_id,))
        if not lote:
            raise ValueError(f"Lote IATF {lote_id} no encontrado.")

        lote_d = dict(lote)
        animales_lote = self.query(
            "SELECT * FROM lote_iatf_animales WHERE lote_id = ? AND estado_animal = 'SINCRONIZANDO'",
            (lote_id,)
        )
        fecha_insem = fecha or lote_d.get("fecha_iatf") or date.today().isoformat()
        toro_final = toro_pajuela or lote_d.get("toro_pajuela")
        ins_final = inseminador or lote_d.get("inseminador")

        inseminadas = 0
        errores = []
        pajuelas_consumidas = 0
        animales_inseminados = []

        for a in animales_lote:
            ad = dict(a)
            tag = ad["tag"]
            toro_vaca = ad.get("toro_pajuela") or toro_final
            ins_vaca = ad.get("inseminador") or ins_final
            try:
                sid = self.registrar_servicio(
                    vaca_tag=tag,
                    toro_pajilla=toro_vaca,
                    inseminador=ins_vaca,
                    tipo_servicio="IATF",
                    fecha=fecha_insem,
                )
                self.conn.execute(
                    """UPDATE lote_iatf_animales
                       SET estado_animal = 'INSEMINADA',
                           servicio_id = ?,
                           toro_pajuela = ?,
                           inseminador = ?
                       WHERE id = ?""",
                    (sid, toro_vaca, ins_vaca, ad["id"])
                )
                inseminadas += 1
                animales_inseminados.append(tag)
                if toro_vaca:
                    try:
                        if self.descontar_pajuela(toro_vaca, cantidad=1):
                            pajuelas_consumidas += 1
                    except Exception:
                        pass
            except Exception as e:
                errores.append(f"{tag}: {str(e)}")

        self.conn.execute(
            """UPDATE lotes_iatf
               SET estado = 'IATF_REALIZADA',
                   toro_pajuela = COALESCE(?, toro_pajuela),
                   inseminador = COALESCE(?, inseminador)
               WHERE id = ?""",
            (toro_final, ins_final, lote_id)
        )
        self.conn.commit()

        return {
            "ok": len(errores) == 0,
            "lote_id": lote_id,
            "total_hembras": len(animales_lote),
            "inseminadas": inseminadas,
            "servicios_creados": inseminadas,
            "pajuelas_consumidas": pajuelas_consumidas,
            "pajuelas_descontadas": pajuelas_consumidas,
            "animales": animales_inseminados,
            "toro": toro_final,
            "inseminador": ins_final,
            "fecha": fecha_insem,
            "errores": errores,
        }

    def evaluar_metricas_iatf(self) -> dict[str, Any]:
        """Calcula el consolidado zootécnico global de IATF por lotes y por protocolos/marcas."""
        lotes = self.listar_lotes_iatf()
        total_lotes = len(lotes)
        lotes_activos = sum(1 for l in lotes if l.get("estado") in ("PLANIFICADO", "EN_CURSO"))
        total_sincronizadas = sum(l.get("resumen", {}).get("sincronizadas", 0) for l in lotes)
        total_inseminadas = sum(l.get("resumen", {}).get("inseminadas", 0) for l in lotes)
        total_prenadas = sum(l.get("resumen", {}).get("prenadas", 0) for l in lotes)
        total_vacias = sum(l.get("resumen", {}).get("vacias", 0) for l in lotes)
        diag_total = total_prenadas + total_vacias
        tasa_global = round((total_prenadas / diag_total) * 100, 1) if diag_total > 0 else None

        # Desglose por protocolo y marcas
        por_protocolo = {}
        for l in lotes:
            pnom = l.get("protocolo_nombre") or "General"
            if pnom not in por_protocolo:
                por_protocolo[pnom] = {"lotes": 0, "inseminadas": 0, "prenadas": 0, "vacias": 0}
            por_protocolo[pnom]["lotes"] += 1
            por_protocolo[pnom]["inseminadas"] += l.get("resumen", {}).get("inseminadas", 0)
            por_protocolo[pnom]["prenadas"] += l.get("resumen", {}).get("prenadas", 0)
            por_protocolo[pnom]["vacias"] += l.get("resumen", {}).get("vacias", 0)

        for pnom, st in por_protocolo.items():
            diag_p = st["prenadas"] + st["vacias"]
            st["tasa_prenez_pct"] = round((st["prenadas"] / diag_p) * 100, 1) if diag_p > 0 else None

        return {
            "total_lotes": total_lotes,
            "lotes_activos": lotes_activos,
            "total_sincronizadas": total_sincronizadas,
            "total_inseminadas": total_inseminadas,
            "total_prenadas": total_prenadas,
            "total_vacias": total_vacias,
            "tasa_prenez_global_pct": tasa_global,
            "por_protocolo": por_protocolo,
        }


# =========================================================================== #
# Biblioteca de Protocolos Hormonales IATF Estándar (Dosis y Marcas de Campo) #
# =========================================================================== #
PROTOCOLOS_IATF_DEFAULT = [
    {
        "nombre": "Convencional 8 Días con eCG (Carne / Doble Propósito)",
        "categoria": "CARNE_DOBLE_PROPOSITO",
        "descripcion": "Protocolo de 3 manejos con Dispositivo de Progesterona (DIB/CIDR) + eCG. Ideal para vacas con cría al pie o en anestro.",
        "duracion_dias": 10,
        "pasos": [
            {
                "paso": 0,
                "dia_relativo": 0,
                "accion": "Colocación de Dispositivo P4 + Benzoato de Estradiol",
                "descripcion": "Insertar dispositivo intravaginal P4 (1.0g) y aplicar inductor folicular.",
                "productos": [
                    {
                        "tipo": "Dispositivo Intravaginal",
                        "principio_activo": "Progesterona (P4) 1.0g",
                        "marcas_sugeridas": ["DIB 1.0g (Syntex)", "Cronipres 1.0g (Biogénesis)", "CIDR (Zoetis)"],
                        "dosis_sugerida": "1 dispositivo",
                        "via": "Intravaginal",
                    },
                    {
                        "tipo": "Inductor de Onda Folicular",
                        "principio_activo": "Benzoato de Estradiol 2.0mg",
                        "marcas_sugeridas": ["Sincrodiol (Ourofino)", "Gonadiol (Zoetis)", "Bioestrogen"],
                        "dosis_sugerida": "2.0 ml (2.0 mg)",
                        "via": "Intramuscular (IM)",
                    },
                ],
            },
            {
                "paso": 1,
                "dia_relativo": 8,
                "accion": "Retiro de Dispositivo P4 + PGF2α + Cipionato Estradiol + eCG",
                "descripcion": "Retirar dispositivo y aplicar luteolítico + inductor de ovulación + estimulador folicular.",
                "productos": [
                    {
                        "tipo": "Prostaglandina (Luteolítico)",
                        "principio_activo": "D-Cloprostenol / Dinoprost",
                        "marcas_sugeridas": ["Ciclase DL (Syntex)", "Lutalyse (Zoetis)", "Sincrocio (Ourofino)"],
                        "dosis_sugerida": "2.0 ml (150 µg)",
                        "via": "Intramuscular (IM)",
                    },
                    {
                        "tipo": "Inductor de Ovulación",
                        "principio_activo": "Cipionato de Estradiol (ECP)",
                        "marcas_sugeridas": ["ECP (Zoetis)", "SincroCP (Ourofino)", "Cipiosyn"],
                        "dosis_sugerida": "0.5 - 1.0 ml (0.5 - 1.0 mg)",
                        "via": "Intramuscular (IM)",
                    },
                    {
                        "tipo": "Estimulador Folicular (eCG)",
                        "principio_activo": "Gonadotropina Coriónica Equina (eCG)",
                        "marcas_sugeridas": ["Novormon (Syntex/Zoetis)", "Folligon (MSD)", "SincroeCG"],
                        "dosis_sugerida": "1.5 - 2.0 ml (300 - 400 UI)",
                        "via": "Intramuscular (IM)",
                        "nota": "Clave en vacas con cría o anestro",
                    },
                ],
            },
            {
                "paso": 2,
                "dia_relativo": 10,
                "hora_sugerida": "08:00",
                "accion": "Inseminación Artificial a Tiempo Fijo (IATF)",
                "descripcion": "Inseminar a todo el lote a las 48-52 horas de retirado el dispositivo. No requiere detección de celo.",
                "productos": [
                    {
                        "tipo": "Inductor Ovulatorio (Opcional)",
                        "principio_activo": "GnRH (Acetato de Buserelina)",
                        "marcas_sugeridas": ["Conceptal (MSD)", "Gonasyn", "Cystorelin"],
                        "dosis_sugerida": "2.5 ml (10 µg)",
                        "via": "Intramuscular (IM)",
                        "nota": "Opcional si la hembra no muestra celo franco",
                    }
                ],
            },
            {
                "paso": 3,
                "dia_relativo": 40,
                "accion": "Diagnóstico de Gestación (Ecografía / Tacto)",
                "descripcion": "Chequeo ecográfico a los 30 días post-IATF para confirmar preñeces y evaluar tasa de preñez del protocolo.",
                "productos": [],
            },
        ],
    },
    {
        "nombre": "Convencional 8 Días Lechería Especializada",
        "categoria": "LECHE",
        "descripcion": "Protocolo de 3 manejos con Progesterona adaptado a vacas en ordeño de alta y media producción.",
        "duracion_dias": 10,
        "pasos": [
            {
                "paso": 0,
                "dia_relativo": 0,
                "accion": "Colocación Dispositivo P4 + Benzoato de Estradiol",
                "descripcion": "Dispositivo DIB 1.0g + 2.0mg Benzoato de Estradiol",
                "productos": [
                    {"tipo": "Dispositivo P4", "principio_activo": "Progesterona 1.0g", "marcas_sugeridas": ["DIB 1.0g", "CIDR"], "dosis_sugerida": "1 dispositivo", "via": "Intravaginal"},
                    {"tipo": "Inductor", "principio_activo": "Benzoato de Estradiol 2.0mg", "marcas_sugeridas": ["Sincrodiol", "Gonadiol"], "dosis_sugerida": "2.0 ml", "via": "IM"},
                ],
            },
            {
                "paso": 1,
                "dia_relativo": 8,
                "accion": "Retiro Dispositivo P4 + Prostaglandina + Cipionato Estradiol",
                "descripcion": "Retirar dispositivo + 2ml PGF2α + 1ml Cipionato de Estradiol",
                "productos": [
                    {"tipo": "Luteolítico", "principio_activo": "D-Cloprostenol", "marcas_sugeridas": ["Ciclase DL", "Lutalyse", "Sincrocio"], "dosis_sugerida": "2.0 ml", "via": "IM"},
                    {"tipo": "Inductor Ovulación", "principio_activo": "Cipionato Estradiol", "marcas_sugeridas": ["ECP", "SincroCP"], "dosis_sugerida": "0.5 - 1.0 ml", "via": "IM"},
                ],
            },
            {
                "paso": 2,
                "dia_relativo": 10,
                "hora_sugerida": "09:00",
                "accion": "Inseminación Artificial a Tiempo Fijo (52-54h post-retiro)",
                "descripcion": "Inseminar a tiempo fijo. Aplicar GnRH en vacas altas productoras.",
                "productos": [
                    {"tipo": "GnRH", "principio_activo": "Buserelina 10µg", "marcas_sugeridas": ["Conceptal"], "dosis_sugerida": "2.5 ml", "via": "IM"},
                ],
            },
            {
                "paso": 3,
                "dia_relativo": 42,
                "accion": "Diagnóstico Gestacional (Ecógrafo)",
                "descripcion": "Evaluación por ecógrafo a los 32 días post-servicio.",
                "productos": [],
            },
        ],
    },
    {
        "nombre": "J-Synch 6 Días (Novillas de Vientre)",
        "categoria": "NOVILLAS",
        "descripcion": "Protocolo de proestro prolongado con dispositivo de menor dosis (0.5g) para novillas de levante aptas.",
        "duracion_dias": 9,
        "pasos": [
            {
                "paso": 0,
                "dia_relativo": 0,
                "accion": "Dispositivo P4 (0.5g) + Benzoato de Estradiol",
                "descripcion": "Colocación de dispositivo P4 dosis baja + 1.0-2.0mg BE",
                "productos": [
                    {"tipo": "Dispositivo", "principio_activo": "Progesterona 0.5g", "marcas_sugeridas": ["DIB 0.5g", "Cronipres 0.5g"], "dosis_sugerida": "1 dispositivo", "via": "Intravaginal"},
                    {"tipo": "Inductor", "principio_activo": "Benzoato de Estradiol 2.0mg", "marcas_sugeridas": ["Sincrodiol"], "dosis_sugerida": "1.0 - 2.0 ml", "via": "IM"},
                ],
            },
            {
                "paso": 1,
                "dia_relativo": 6,
                "accion": "Retiro Dispositivo P4 + PGF2α + eCG 300 UI",
                "descripcion": "Retiro del dispositivo + Prostaglandina + eCG (sin estrógeno al retiro en J-Synch)",
                "productos": [
                    {"tipo": "Luteolítico", "principio_activo": "D-Cloprostenol", "marcas_sugeridas": ["Ciclase DL", "Lutalyse"], "dosis_sugerida": "2.0 ml", "via": "IM"},
                    {"tipo": "eCG", "principio_activo": "eCG 300 UI", "marcas_sugeridas": ["Novormon", "Folligon"], "dosis_sugerida": "1.5 ml (300 UI)", "via": "IM"},
                ],
            },
            {
                "paso": 2,
                "dia_relativo": 9,
                "hora_sugerida": "08:00",
                "accion": "IATF a las 72 horas + GnRH obligatoria",
                "descripcion": "Inseminar a las 72h post-retiro aplicando GnRH (Conceptal) a todas las novillas.",
                "productos": [
                    {"tipo": "GnRH", "principio_activo": "Buserelina 10µg", "marcas_sugeridas": ["Conceptal"], "dosis_sugerida": "2.5 ml", "via": "IM"},
                ],
            },
            {
                "paso": 3,
                "dia_relativo": 39,
                "accion": "Diagnóstico de Gestación",
                "descripcion": "Chequeo ecográfico a 30 días post IATF.",
                "productos": [],
            },
        ],
    },
]


