"""QueryEngine: enrutador de lenguaje natural que compone los mixins de dominio
(reproducción, sanidad, pasturas, inventario, historial) en una sola API pública."""
from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, timedelta

from ...db.database import SQL_POTRERO_REAL, Database
from ...parsers import nlp_engine as nlu
from ...utils import iso, normalizar
from .helpers import MESES, NOMBRE_MES, RE_MES_NOMBRE, RE_TIENE_PERIODO, _potrero_variantes, extraer_nombre_potrero
from .analisis import AnalisisQueryMixin
from .eventos import SUGERENCIAS, EventosQueryMixin, validar_consulta
from .hato import HatoQueryMixin
from .historial import HistorialQueryMixin
from .inventario import InventarioQueryMixin
from .pasturas import PasturasQueryMixin
from .reproduccion import ReproduccionQueryMixin
from .sanidad import SanidadQueryMixin

_logger_sin_entender = logging.getLogger("bitacora.consultas_sin_entender")


def _registrar_consulta_sin_entender(texto: str) -> None:
    """Registra en un archivo aparte las preguntas que el bot no entendió, para
    revisar periódicamente qué frases reales de campo hace falta soportar."""
    try:
        ruta = os.environ.get("CONSULTAS_SIN_ENTENDER_LOG", "data/consultas_sin_entender.log")
        directorio = os.path.dirname(ruta)
        if directorio and not os.path.exists(directorio):
            os.makedirs(directorio, exist_ok=True)
        with open(ruta, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')}\t{texto.strip()}\n")
    except Exception:
        _logger_sin_entender.debug("No se pudo registrar consulta sin entender: %s", texto, exc_info=True)


class QueryEngine(
    AnalisisQueryMixin,
    EventosQueryMixin,
    HatoQueryMixin,
    HistorialQueryMixin,
    InventarioQueryMixin,
    PasturasQueryMixin,
    SanidadQueryMixin,
    ReproduccionQueryMixin,
):
    """Responde preguntas frecuentes del personal de campo."""

    extraer_nombre_potrero = staticmethod(extraer_nombre_potrero)

    def __init__(self, db: Database, hoy: date | None = None, ver_precios: bool = True,
                 nombre: str | None = None):
        self.db = db
        self.hoy = hoy or date.today()
        # El TRABAJADOR no ve finanzas en la app; el chat tampoco le da precios.
        self.ver_precios = ver_precios
        # Memoria de la última respuesta: el chat la devuelve en la siguiente
        # pregunta para entender "¿y el mes pasado?" (ver _con_memoria).
        self.contexto: dict = {}
        self.entendida = True
        self.nombre = (nombre or "").strip().split(" ")[0][:20]  # para saludar

    def _rango_periodo(self, t: str) -> tuple[str, str, str] | None:
        """Detecta una frase de periodo en el texto normalizado y devuelve
        (fecha_desde_iso, fecha_hasta_iso, etiqueta_legible), o None si no
        hay ninguna. "Este mes" y "este año" son de calendario (desde el día
        1 hasta hoy), igual que un mes con nombre ("octubre", "octubre de
        2025"); "esta semana" y "últimos N días" son ventanas desde hoy."""
        if re.search(r"\bmes\s+pasado\b", t):
            primer_dia_actual = self.hoy.replace(day=1)
            ultimo_dia_pasado = primer_dia_actual - timedelta(days=1)
            return self._rango_mes(ultimo_dia_pasado.year, ultimo_dia_pasado.month, "el mes pasado")
        if re.search(r"\ba[nñ]o\s+pasado\b", t):
            desde = date(self.hoy.year - 1, 1, 1)
            hasta = date(self.hoy.year - 1, 12, 31)
            return iso(desde), iso(hasta), f"el año pasado ({self.hoy.year - 1})"
        if re.search(r"\beste\s+a[nñ]o\b", t):
            return iso(date(self.hoy.year, 1, 1)), iso(self.hoy), f"este año ({self.hoy.year})"
        if re.search(r"\besta\s+semana\b", t):
            return iso(self.hoy - timedelta(days=7)), iso(self.hoy), "esta semana"
        if re.search(r"\beste\s+mes\b", t):
            return self._rango_mes(self.hoy.year, self.hoy.month, "este mes")
        if re.search(r"\bhoy\b", t):
            return iso(self.hoy), iso(self.hoy), "hoy"
        if re.search(r"\bayer\b", t):
            ayer = iso(self.hoy - timedelta(days=1))
            return ayer, ayer, f"ayer ({ayer})"
        if re.search(r"\bantier\b|\banteayer\b", t):
            antier = iso(self.hoy - timedelta(days=2))
            return antier, antier, f"anteayer ({antier})"
        if re.search(r"\bsemana\s+pasada\b", t):
            lunes = self.hoy - timedelta(days=self.hoy.weekday() + 7)
            fin = lunes + timedelta(days=6)
            return iso(lunes), iso(fin), f"la semana pasada ({iso(lunes)} al {iso(fin)})"
        m = re.search(r"\bultim[oa]s?\s+(?:(\d+)\s+)?(semana|mes|a[nñ]o)", t)
        if m:
            n = max(1, min(int(m.group(1) or 1), 600))
            dias = {"s": 7, "m": 30, "a": 365}[m.group(2)[0]] * n
            nombre = {"s": ("la última semana", "las últimas {} semanas"), "m": ("el último mes", "los últimos {} meses"),
                      "a": ("el último año", "los últimos {} años")}[m.group(2)[0]]
            etiqueta = "en " + (nombre[0] if n == 1 else nombre[1].format(n))
            return iso(max(self.hoy - timedelta(days=min(dias, 36500)), date(1900, 1, 1))), iso(self.hoy), etiqueta
        m = re.search(r"ultimos?\s+(\d+)\s+dias", t)
        if m:
            n = int(m.group(1))
            return iso(self.hoy - timedelta(days=n)), iso(self.hoy), f"los últimos {n} días"
        m = re.search(RE_MES_NOMBRE, t)
        if m:
            mes = MESES[m.group(1)]
            anio = int(m.group(2)) if m.group(2) else (
                self.hoy.year if mes <= self.hoy.month else self.hoy.year - 1)
            return self._rango_mes(anio, mes, f"en {NOMBRE_MES[mes]} {anio}")
        m = re.search(r"\b(?:en|del?|durante)\s+(?:el\s+)?(?:a[nñ]o\s+)?(20\d\d)\b", t)
        if m:
            anio = int(m.group(1))
            return iso(date(anio, 1, 1)), iso(date(anio, 12, 31)), f"en {anio}"
        if re.search(r"\bdel\s+mes\b", t):
            return self._rango_mes(self.hoy.year, self.hoy.month, "este mes")
        return None

    def _rango_mes(self, anio: int, mes: int, etiqueta: str) -> tuple[str, str, str]:
        """Mes de calendario completo (o hasta hoy si es el mes en curso)."""
        desde = date(anio, mes, 1)
        siguiente = date(anio + (mes == 12), mes % 12 + 1, 1)
        hasta = min(siguiente - timedelta(days=1), self.hoy)
        if etiqueta == "este mes":
            etiqueta = f"este mes ({NOMBRE_MES[mes]}, del 1 al {hasta.day})"
        elif etiqueta == "el mes pasado":
            etiqueta = f"el mes pasado ({NOMBRE_MES[mes]} {anio})"
        return iso(desde), iso(hasta), etiqueta

    def responder(self, texto: str, anterior: dict | None = None) -> str:
        """Responde la pregunta. ``anterior`` es el ``contexto`` que dejó la
        respuesta previa del mismo chat (opcional). Después de llamar,
        ``self.contexto`` trae la memoria para la siguiente y
        ``self.entendida`` dice si se supo contestar."""
        self.contexto, self.entendida = {}, True
        t = normalizar(texto)
        tag = nlu.extraer_tag(texto)
        texto, consulta = self._con_memoria(texto, t, tag, anterior)
        respuesta = self._responder_evento(consulta) if consulta else self._responder_reglas(texto)
        # Una palabra suelta tomada como arete ("No hay registros para la
        # vendidos") no es una respuesta: se trata como no entendida.
        t2, suelta = normalizar(texto), nlu.extraer_tag(texto)
        if respuesta and suelta and not any(c.isdigit() for c in suelta) and self.db.resolve_animal(suelta) is None \
                and re.match(r"No (?:hay|se encontr)", respuesta) and re.search(rf"\b{re.escape(suelta)}\b", respuesta):
            respuesta = None
        if respuesta is None:
            respuesta = self._responder_con_ia(texto)
        if respuesta is None:
            _registrar_consulta_sin_entender(texto)
            self.entendida, self.contexto = False, {}
            return self._ayuda(texto)
        animal = self._animal_mencionado(t2, suelta)
        if animal:
            self.contexto.setdefault("tag", animal)
            # Tal como se escribió (arete o nombre), para cambiarlo en "¿y la V060?".
            if suelta and any(c.isdigit() for c in suelta):
                self.contexto["mencion"] = suelta
            else:
                fila = self.db.get_animal(animal)
                self.contexto["mencion"] = normalizar(fila["nombre"]) if fila and fila["nombre"] else animal
        self.contexto["texto"] = texto[:200]
        return respuesta

    def _responder_con_ia(self, texto: str) -> str | None:
        """La IA traduce la pregunta a una consulta o a una pregunta conocida;
        la respuesta sale de la base por el mismo camino de siempre."""
        from ...llm.consultas import interpretar_pregunta
        d = interpretar_pregunta(texto, self.hoy)
        if not isinstance(d, dict) or d.get("nada"):
            return None
        consulta = validar_consulta(d, self.hoy)
        if consulta:
            return self._responder_evento(consulta)
        pregunta = d.get("pregunta")
        if isinstance(pregunta, str) and pregunta.strip() and "{" not in pregunta:
            return self._responder_reglas(pregunta.strip()[:120])
        return None

    def _responder_reglas(self, texto: str) -> str | None:
        """Respuesta por reglas, o None si ninguna entiende la pregunta."""
        t = normalizar(texto)
        tag = nlu.extraer_tag(texto)
        # extraer_tag a veces toma una palabra suelta sin dígitos como si fuera
        # un arete (ej. "semana", "lote", "vendidas") cuando en realidad la
        # frase es una pregunta agregada, no sobre un animal puntual. Los
        # aretes reales de esta finca siempre traen un dígito (N065, 47,
        # JA26...) o son nombres propios de verdad (patricia) — para las
        # ramas que solo deben activarse SIN un animal puntual, se usa esta
        # señal más estricta en vez del `tag` crudo.
        tag_con_digito = bool(tag) and any(c.isdigit() for c in tag)

        # 0. Consultas de ayuda sobre el uso del sistema, instalación o modo offline
        if re.search(r"\b(?:como\s+(?:se\s+)?instal[ao]|como\s+instalar|instalar\s+app|instalar\s+la\s+app|instalacion|como\s+(?:se\s+)?descarg[ao]|descargar\s+app)\b", t):
            return self._ayuda_instalar_app()
        if re.search(r"\b(?:sin\s+internet|sin\s+conexion|modo\s+offline|offline|fuera\s+de\s+linea|como\s+funciona\s+sin\s+senal|sin\s+senal)\b", t):
            return self._ayuda_modo_offline()
        if re.search(r"\b(?:como\s+(?:se\s+)?pesa[rn]?|pesaje\s+en\s+manga|manga\s+corral|pesar\s+ganado|pesar\s+animales|pesar\s+en\s+la\s+manga|pesar\s+en\s+manga|pesaje\s+manga|pesajes?\s+continuos?)\b", t) and not tag_con_digito:
            return self._ayuda_manga_pesaje()
        if re.search(r"\b(?:(?:rectificar|cambiar|editar|corregir)\s+(?:el\s+|la\s+|un\s+|una\s+)?(?:chapeta|arete|numero|tag)(?:\s+del?\s+animal)?|chapetas?\s+(?:equivocada|mal\s+le[ií]da)|aretes?\s+(?:equivocado|mal\s+le[ií]do)|le[ií]\s+mal\s+(?:la\s+|el\s+)?(?:chapeta|arete|numero))\b", t):
            return self._ayuda_rectificar_chapeta()
        if re.search(r"\b(?:ayuda|como\s+funciona|que\s+puedes\s+hacer|que\s+puedo\s+preguntar|manual|guia|tutorial)\b", t) and not tag_con_digito:
            return self._ayuda_general_sistema()

        # 0b. Lo que pasó en la finca (último, cuántos, plata, a quién) y
        # comparaciones del hato. Ver eventos.py y analisis.py.
        r_general = self._responder_analisis(t, tag) or self._responder_general(t, tag)
        if r_general:
            return r_general
        consulta = self._interpretar_evento(t, tag)
        if consulta:
            return self._responder_evento(consulta)

        # 1. Ubicación y potrero del animal (ej. "¿en qué potrero está patricia?", "¿dónde está la vaca 47?")
        if (
            re.search(r"\b(?:donde\s+esta|donde\s+anda|donde\s+se\s+encuentra|en\s+que\s+potrero|ubicacion)\b", t)
            or (tag and re.search(r"\bpotrero\b", t) and re.search(r"\b(?:esta|anda|se\s+encuentra|quedo)\b", t))
        ):
            return self._ubicacion_animal(tag)

        # 1b. Traslados y movimientos de potrero (ej. "¿cuándo se movió patricia?", "¿cuándo fue el traslado de la 47?")
        if tag and re.search(r"\b(?:cuando\s+se\s+movi[oó]|cuando\s+se\s+traslad[oó]|cuando\s+se\s+cambi[oó]|cuando\s+fue\s+el\s+traslado|cuando\s+entr[oó]|traslados?|movimientos?)\b", t):
            return self._ultimo_traslado(tag)

        # 1c. Hato presente: conteos por categoría, estado reproductivo y
        # listas de Tareas. Solo sin animal puntual, sin potrero, raza, edad
        # en años, periodo ni eventos históricos (vendidos, muertos, nacidos),
        # que tienen sus propias ramas más abajo.
        if not tag_con_digito:
            r_hato = self._responder_hato(t)
            if r_hato:
                return r_hato

        # 1c-bis. Conteos de inventario por edad exacta o por estado (vendidos/muertos).
        # "cuant" (sin exigir la palabra completa) para tolerar errores de dictado
        # por voz como "cuantoa" en vez de "cuantos".
        m_edad = re.search(r"\b(\d+)\s*a[nñ]os?\b", t)
        if m_edad and re.search(r"\bcuant|\bhay\b", t) and not re.search(r"\bdias?\s+abiert", t):
            anios = int(m_edad.group(1))
            sexo_edad = None
            if re.search(r"\bvacas?\b|\bhembras?\b", t):
                sexo_edad = "hembra"
            elif re.search(r"\btoros?\b|\bmachos?\b", t):
                sexo_edad = "macho"
            return self._inventario_por_edad(anios, sexo=sexo_edad)

        # Cualquier frase de periodo reconocida (este mes, esta semana, últimos
        # N días, este año, mes pasado, año pasado).
        _TIENE_PERIODO = RE_TIENE_PERIODO

        # Ventas/compras/entradas/salidas acotadas a un periodo (ej. "vendieron
        # este mes") usan la tabla movimientos (con fecha real); van antes del
        # conteo histórico sin fecha para no perder el filtro de tiempo.
        if re.search(r"\bvendid[oa]s?\b|\bvend[ií][oó]\b|\bvendieron\b|\bventas?\b", t) and re.search(_TIENE_PERIODO, t):
            rango = self._rango_periodo(t)
            if rango:
                return self._movimientos_periodo("VENTA", rango[0], rango[1], rango[2])
        if re.search(r"\bcomprad[oa]s?\b|\bcompr[oó]\b|\bcompraron\b|\bcompramos\b|\bcompras?\b", t) and re.search(_TIENE_PERIODO, t):
            rango = self._rango_periodo(t)
            if rango:
                return self._movimientos_periodo("COMPRA", rango[0], rango[1], rango[2])
        if re.search(r"\bentrad[oa]s?\b|\bentraron\b|\bingresaron\b", t) and re.search(_TIENE_PERIODO, t):
            rango = self._rango_periodo(t)
            if rango:
                return self._movimientos_periodo("ENTRADA", rango[0], rango[1], rango[2])
        if re.search(r"\bsalid[oa]s?\b|\bsalieron\b", t) and re.search(_TIENE_PERIODO, t):
            rango = self._rango_periodo(t)
            if rango:
                return self._movimientos_periodo("SALIDA", rango[0], rango[1], rango[2])
        if re.search(r"\bmuert[oa]s?\b|\bmuri[oó]\b|\bmurieron\b|\bmuertes?\b", t) and re.search(_TIENE_PERIODO, t) and not tag_con_digito:
            rango = self._rango_periodo(t)
            if rango:
                return self._muertes_periodo(rango[0], rango[1], rango[2])
        # Crías pendientes de destete hoy ("cuántos terneros machos hay para
        # destetar"): animales activos en edad de destete, no destetes pasados.
        if re.search(r"\bdestetar\b|\b(?:para|por|pendientes?\s+de|edad\s+de)\s+destete\b", t):
            sexo_dest = "hembra" if re.search(r"\bhembras?\b|\bternera", t) else (
                "macho" if re.search(r"\bmachos?\b|\btoretes?\b", t) else None)
            return self._crias_para_destetar(sexo_dest)
        if re.search(r"\bdestet[eé]s?\b", t) and re.search(_TIENE_PERIODO, t):
            rango = self._rango_periodo(t)
            if rango:
                return self._destetes_periodo(rango[0], rango[1], rango[2])
        if re.search(r"\bdestet[eé]s?\b", t) and re.search(r"\bcuant|\bhay\b", t):
            return self._destetes_periodo("0001-01-01", iso(self.hoy), "en total")

        if re.search(r"\bvendid[oa]s?\b|\bvend[ií][oó]\b|\bvendieron\b", t) and re.search(r"\bcuant|\bhay\b", t):
            sexo_vendido = "hembra" if re.search(r"\bvacas?\b|\bhembras?\b", t) else ("macho" if re.search(r"\btoros?\b|\bmachos?\b", t) else None)
            return self._conteo_por_estado("VENDIDO", sexo=sexo_vendido)
        if re.search(r"\bmuert[oa]s?\b|\bmuri[oó]\b|\bmurieron\b", t) and re.search(r"\bcuant|\bhay\b", t) and not tag_con_digito:
            sexo_muerto = "hembra" if re.search(r"\bvacas?\b|\bhembras?\b", t) else ("macho" if re.search(r"\btoros?\b|\bmachos?\b", t) else None)
            return self._conteo_por_estado("MUERTO", sexo=sexo_muerto)

        # Conteo de animales por raza (ej. "cuántas vacas holstein hay",
        # "cuántos animales raza gyr hay"). Va antes de la sección 8 porque
        # el nombre de la raza no debe caer en el resumen general genérico.
        m_raza = re.search(r"\braza\s+([a-z]+)\b", t) or re.search(
            r"\b(holstein|gyr|brahman|cebu|pardo\s*suizo|ayrshire|normando|simental|angus|charolais|nelore|guzerat|romosinuano)\b", t
        )
        if m_raza and re.search(r"\bcuant|\bhay\b", t):
            raza_buscada = m_raza.group(1)
            sexo_raza = "hembra" if re.search(r"\bvacas?\b|\bhembras?\b", t) else ("macho" if re.search(r"\btoros?\b|\bmachos?\b", t) else None)
            return self._inventario_por_raza(raza_buscada, sexo=sexo_raza)

        # "Qué potrero tiene más animales"
        if re.search(r"\bpotrero", t) and re.search(r"\bmas\s+animales\b|\bmayor\s+cantidad\b", t):
            return self._potrero_con_mas_animales()

        # Conteo de animales por umbral de peso (ej. "cuántos animales pesan
        # más de 400 kilos"). Va antes de que "400" se confunda con un tag.
        m_peso = re.search(r"\bmas\s+de\s+(\d+)\s*(?:kg|kilos?)\b", t) or re.search(r"\bmenos\s+de\s+(\d+)\s*(?:kg|kilos?)\b", t)
        if m_peso and re.search(r"\bpesan?\b|\bpeso\b", t):
            umbral_peso = float(m_peso.group(1))
            comparador_peso = "menor" if re.search(r"\bmenos\s+de\b", t) else "mayor"
            return self._animales_por_peso(umbral_peso, comparador=comparador_peso)

        # 1c. Consultas de lista de reproducción (varios animales a la vez, no un tag puntual)
        if re.search(r"\bdias?\s+abiert[oa]s?\b", t) and tag_con_digito and not re.search(r"\bmas\s+de\b", t):
            return self._dias_abiertos_animal(tag)
        if re.search(r"\bdias?\s+abiert[oa]s?\b|\babiertas?\b.*\bmas\s+de\s+\d+\s+dias\b", t):
            m = re.search(r"(\d+)\s*dias?\s+abiert[oa]s?", t) or re.search(r"mas\s+de\s+(\d+)", t)
            umbral = int(m.group(1)) if m else 90
            return self._dias_abiertos_mayor(umbral)
        # Partos de un periodo: "partos este mes", "partos de octubre", "vacas
        # paridas este mes", "cuántas vacas parieron en octubre". Sin periodo,
        # "cuántas vacas parieron" se entiende como el mes en curso.
        _RE_PARIERON = r"\bpartos?\b|\bparid[ao]s\b|\bparieron\b|\bpariero\b"
        if re.search(_RE_PARIERON, t) and re.search(_TIENE_PERIODO, t) and not tag_con_digito:
            rango = self._rango_periodo(t)
            if rango:
                return self._partos_periodo(rango[0], rango[1], rango[2])
        if re.search(r"\bparieron\b", t) and not tag_con_digito:
            return self._partos_periodo(*self._rango_mes(self.hoy.year, self.hoy.month, "este mes"))
        # "terneras nacidas este mes" = crías hembra; "terneros machos" = machos.
        _RE_CRIA_HEMBRA = r"\bhembra[s]?\b|\bterneras?\b|\bbecerras?\b|\bterneritas?\b"
        if re.search(r"\btern|\bcrias?\b|\banimales?\b|\bnacimientos?\b|\bbecerr", t) and re.search(r"\bnaci", t) and not re.search(r"\bmacho[s]?\b|" + _RE_CRIA_HEMBRA, t):
            rango_crias = self._rango_periodo(t) if re.search(_TIENE_PERIODO, t) else None
            if rango_crias:
                return self._partos_periodo(rango_crias[0], rango_crias[1], rango_crias[2])
            return self._partos_periodo("0001-01-01", iso(self.hoy), "en total (histórico)")
        if re.search(r"\btern|\bcrias?\b|\bbecerr", t) and re.search(r"\bmacho[s]?\b|" + _RE_CRIA_HEMBRA, t) and re.search(r"\bnaci", t):
            sexo = "macho" if re.search(r"\bmacho", t) else "hembra"
            rango_crias = self._rango_periodo(t) if re.search(_TIENE_PERIODO, t) else None
            if rango_crias:
                return self._crias_por_sexo(sexo, desde=rango_crias[0], hasta=rango_crias[1], etiqueta=rango_crias[2])
            return self._crias_por_sexo(sexo)
        if re.search(r"\bproxim[ao]s?\s+a?\s*parir\b|\bvan\s+a\s+parir\b", t):
            return self._vacas_proximas_parir()
        if re.search(r"\bsecar\b", t) or (re.search(r"\blactancia\b", t) and re.search(r"\bdias\b", t)):
            return self._vacas_lactancia_larga()
        # "Hembras que debían haber parido" (manual SG 13.13): FEP vencida sin
        # parto registrado desde ese servicio.
        if re.search(r"\bdeb[ií]an?\s+haber\s+parido\b", t) or (
            re.search(r"\batrasad[ao]s?\b", t) and re.search(r"\bpart[oa]|\bvacas?\b|\bpreñ", t)
        ):
            return self._partos_atrasados()
        # "Animales perdiendo peso" (manual SG 13.14): GMD negativa entre los
        # dos últimos pesajes.
        if re.search(
            r"\bperdiendo\s+peso\b|\bperdieron\s+peso\b|\bbajando\s+de\s+peso\b|\bbajaron\s+de\s+peso\b|\bperdiendo\s+kilos\b",
            t,
        ):
            return self._animales_perdiendo_peso()

        # 2. Partos y maternidad
        if re.search(r"\bcuant[oa]s?\s+partos\b", t):
            # nlu.extraer_tag no reconoce nombres propios tras "tiene" (solo tras "de");
            # se extrae aquí el candidato de forma local sin tocar el extractor compartido.
            m = re.search(r"\bcuant[oa]s?\s+partos\s+tiene\s+(?:la\s+|el\s+)?([a-z0-9]+)", t)
            tag_partos = tag or (m.group(1) if m else None)
            if tag_partos:
                return self._genealogia(tag_partos)
        if re.search(r"\bpari[oó]\b|\bparto\b", t):
            return self._ultimo_parto(tag)

        # 3. Servicios, Inseminación, Termo y Diagnósticos
        if re.search(r"\b(?:stock\s+de\s+(?:pajuelas?|pajillas?)|inventario\s+de\s+(?:pajuelas?|pajillas?)|(?:pajuelas?|pajillas?)\s+disponibles?|cuantas\s+(?:pajuelas?|pajillas?)|canastilla)\b", t):
            return self._stock_pajuelas(codigo_toro=tag or None)
        if re.search(r"\b(?:termo|nitrogeno|tanque\s+criog[eé]nico|recarga\s+de\s+nitr[oó]geno|recargas?\s+de\s+n2)\b", t):
            return self._estado_termo_nitrogeno()
        if re.search(r"\b(?:tasa\s+de\s+concepci[oó]n|servicios\s+por\s+concepci[oó]n|efectividad\s+de\s+toros|kpi\s+reproductivo|kpis\s+reproductivos|s/c)\b", t):
            return self._kpis_concepcion_y_sc(toro=tag or None)
        if re.search(r"\b(?:diagn[oó]sticos?\s+de\s+gestaci[oó]n|ultim[ao]s?\s+palpaciones|palpaciones\s+recientes)\b", t):
            return self._ultimos_diagnosticos_gestacion()

        if re.search(r"\b(?:que\s+vacas?|cuales\s+vacas?|que\s+animales?|a\s+que\s+vacas?|hay\s+para\s+inseminar)\b", t) or not tag:
            if re.search(r"\binsemin|\bservicio\b|\bpajuela\b|\bpajilla\b|\bmonta\b|\btoca.*servicio\b", t):
                return self._inseminacion_programada()
        if tag and (re.search(r"\binsemin|\bservicio\b|\bpajuela\b|\bpajilla\b|\bmonta\b|\bsirvio\b|\bque\s+toro\b", t)):
            return self._ultimo_servicio(tag)
        if re.search(r"\bpalpacion", t) and re.search(r"\bpendiente", t):
            return self._palpacion_pendiente()
        if re.search(r"\binsemin", t) or (
            re.search(r"\b(?:toca|tocan|debo|deben|debemos|tengo que|servir)\b", t)
            and re.search(r"\bservicio\b|\bia\b", t)
        ):
            return self._inseminacion_programada()

        # 4. Secado y retiros
        if re.search(r"\bsecado\b", t):
            return self._secado(tag)
        # 4a. Historial de tratamientos aplicados (distinto del estado de retiro activo)
        if tag and re.search(r"\btratamientos?\b|\bmedicamentos?\b|\baplic|\bpuso\b|\bpusieron\b", t) and re.search(r"\bcuand[oa]\b|\bultim[oa]s?\b|\bque\b", t):
            return self._tratamientos_animal(tag)
        if not tag and re.search(r"\btratamientos?\b", t) and re.search(r"\bultim[oa]s?\b|\baplicados?\b", t):
            return self._ultimos_tratamientos()
        if re.search(r"\bretiro\b|\bmedicamento\b|\bremedio\b|\bordena", t):
            if tag:
                return self._retiro_animal(tag)
            return self._en_retiro()

        # 5. Genealogía, Árbol (3G), Pedigree y Trazabilidad
        if re.search(r"\b(?:madre|padre|mama|papa|genealogia|arbol|pedigree|trazabilidad|linaje|consanguinidad|familia|hijos?|hijas?|crias?)\b", t):
            if tag:
                return self._genealogia(tag)
            if re.search(r"\b(?:genealogia|arbol|pedigree|trazabilidad|linaje|consanguinidad)\b", t):
                return self._genealogia(None)

        # 5b. Notas, Observaciones y Apuntes de Campo
        if re.search(r"\b(?:notas?|observaci[oó]n|observaciones|apuntes?|comentarios?)\b", t):
            palabras_genericas = {"campo", "finca", "general", "generales", "hoy", "ayer", "semana", "mes", "notas", "observacion", "observaciones"}
            tag_es_generico = bool(tag and tag.lower() in palabras_genericas)
            if re.search(r"\b(?:ultim[ao]s?|recientes?|de\s+campo|finca|todas|general|generales)\b", t) or tag_es_generico or not tag:
                if not tag or tag_es_generico or not tag_con_digito:
                    return self._ultimas_notas_campo()
            if tag and not tag_es_generico:
                return self._notas_animal(tag)
            return self._ultimas_notas_campo()

        # 6. Ficha zootécnica
        if re.search(r"\b(?:historial|ficha|hoja de vida|consulta|info|informacion|datos|buscar|ver)\b", t) and tag:
            return self._historial(tag)
        if re.search(r"\b(?:historial|ficha|consulta)\b", t):
            return self._historial(tag)

        # 6b. Producción de leche
        if re.search(r"\blitros?\b|\bleche\b|\bordeñ[eoó]|\bcontrol\s+lechero\b", t):
            if not tag_con_digito and (not tag or self.db.resolve_animal(tag) is None):
                if re.search(r"\bayer\b", t):
                    return self._leche_hato(iso(self.hoy - timedelta(days=1)))
                if re.search(r"\bhoy\b", t):
                    return self._leche_hato(iso(self.hoy))
                return self._leche_hato()
            return self._leche(tag)

        # 7. Pesaje y crecimiento
        if re.search(r"\bpes[oó]\b|\bpesa\b|\bpesaje\b|\bganancia\b|\bgmd\b|\bkg\b|\bkilos\b", t):
            return self._pesaje(tag)

        # 7b. Condición corporal
        if re.search(r"\bcondici[oó]n\s+corporal\b|\bpuntaje\s+corporal\b", t):
            return self._condicion_corporal(tag)

        # 7c. Pluviometría, Clima y Balance Forrajero (Fase 6.2) & NDVI Satelital (Fase 8.2)
        if re.search(r"\b(?:ndvi|sat[eé]lite|satelital|sentinel|indice\s+verde|vigor\s+forrajero|monitoreo\s+satelital)\b", t):
            return self._consulta_ndvi_satelital()

        if re.search(r"\b(?:balance\s+forrajero|balance\s+de\s+pasto|balance\s+materia\s+seca|oferta\s+vs\s+demanda|demanda\s+forrajera|suficiencia\s+forrajera)\b", t) or (
            re.search(r"\bbalance\b", t) and re.search(r"\b(?:pasto|pasturas?|forraj|materia\s+seca|ms)\b", t)
        ):
            return self._balance_forrajero_estacional()

        if re.search(r"\b(?:lluvia|lluvias|pluvi[oó]metr|llov(?:io|ido|iendo)|precipitaci[oó]n|clima\s+ideam|reporte\s+de\s+lluvias?|acumulado\s+de\s+lluvia)\b", t) and not tag_con_digito:
            return self._consulta_lluvias()

        # Ocupación por lote (ej. "días de pastoreo del lote 1")
        if re.search(r"\blote\s+([a-z0-9]+)", t) and re.search(r"\bdias\b|\bpastoreo\b|\bocupaci[oó]n\b|\bdonde\b", t):
            m = re.search(r"\blote\s+([a-z0-9]+)", t)
            return self._lote_ocupacion(m.group(1))

        # Ocupación y rotación de potreros (Voisin)
        if re.search(r"\b(?:ocupaci[oó]n|dias\s+de\s+ocupaci[oó]n|tiempo\s+de\s+ocupaci[oó]n|rotaci[oó]n|rotacion\s+de\s+potreros|rotacion\s+voisin|sobreocupaci[oó]n)\b", t) or re.search(r"\bpotreros?\s+(?:estan\s+)?ocupados?\b", t):
            return self._ocupacion_potreros()

        # Existencias por potrero en formato Software Ganadero (SG)
        if re.search(r"\b(?:existencias?\s+por\s+potreros?|tabla\s+de\s+potreros?|potreros?\s+sg|potreros?\s+software\s+ganadero)\b", t) or (
            re.search(r"\bpotrero", t) and re.search(r"\b(?:existencias?|sg|categor[ií]as?)\b", t)
        ):
            return self._inventario_potreros(formato_sg=True)

        # Consultas combinadas: categoría + potrero en una sola pregunta
        # (ej. "vacas paridas que están en el potrero olegario 1"). Va antes
        # de la sección 8 para que la categoría no se pierda.
        if re.search(r"\bpotrero", t):
            categorias_combo = None
            for palabra, categorias in self.CATEGORIAS_FILTRO.items():
                if re.search(rf"\b{re.escape(palabra)}\b", t):
                    categorias_combo = categorias
                    break
            if categorias_combo:
                nom_pot_combo = extraer_nombre_potrero(texto)
                if nom_pot_combo:
                    return self._animales_en_potrero(nom_pot_combo, categorias_filtro=categorias_combo)

        # Nombre de potrero mencionado sin decir la palabra "potrero" delante
        # (ej. "cuántos animales hay donde olegario", "...en el corral santa
        # martha"). También antes de la sección 8: si no, "cuántos animales..."
        # siempre gana y muestra el resumen general en vez del potrero pedido.
        if re.search(r"\b(?:cuant[oa]s?|hay|donde|estan?|est[aá]n)\b", t):
            campo_pot_temprano = self._potrero_mencionado(t)
            if campo_pot_temprano:
                return self._animales_en_potrero(campo_pot_temprano)

        # 8. Inventario / conteos (consultas diarias: total ganado, total vacas, novillas, inventario potreros) — incluye typo gaando
        if re.search(r"\b(?:total|totales|inventario|cuantos?|cuantas?|cuanto)\b", t) or re.search(r"\bganad", t) or re.search(r"\bga+ndo\b", t):
            # inventario por potrero tiene prioridad si menciona potrero
            if re.search(r"\bpotrero", t):
                # "inventario potreros" o "total por potrero"
                if re.search(r"\b(?:total|inventario|listar|mostrar|resumen|conteo|distribuci[oó]n)\b|\bpor\s+potreros?\b", t):
                    mostrar_vacios = bool(re.search(r"\bvac[ií]os?\b", t))
                    return self._inventario_potreros(mostrar_vacios=mostrar_vacios)
            # conteos de ganado por categoría (ganado, gaando typo, animal/animales, inventario)
            if re.search(r"\b(?:ganado|ganad|ga+ndo|animales?|inventario|hato)\b", t) or re.search(r"\btotal\b.*\b(?:vaca|toro|terner|novill)", t) or re.search(r"\b(?:vaca|toro|terner|novill).*\btotal\b", t):
                # si menciona categoría específica, delegar con filtro
                if re.search(r"\bterner", t):
                    return self._inventario_categoria("terneros")
                if re.search(r"\bnovill", t):
                    return self._inventario_categoria("novillas")
                if re.search(r"\bvaca", t):
                    return self._inventario_categoria("vacas")
                if re.search(r"\btoro", t):
                    return self._inventario_categoria("toros")
                return self._inventario_general()
            # fallback para "total ganado" con typo gaando / ga+ndo
            if re.search(r"\bga+ndo\b", t) or re.search(r"\bga+n?ado\b", t):
                return self._inventario_general()

        if re.search(r"\bpotrero", t) and re.search(r"\bvac[ií]os?\b", t):
            return self._inventario_potreros(mostrar_vacios=True)
        if re.search(r"\bpotrero", t) and re.search(r"\blisto|pastoreo|pastar", t):
            return self._potreros_listos()
        if re.search(r"\bpotrero", t):
            es_consulta_potrero = bool(
                re.search(
                    r"\b(?:que\s+vacas?|que\s+animales?|cuantas?|cuantos?|listar|mostrar|animales\s+en|vacas?\s+en|hay\s+en|est[aá]n?\s+en)\b",
                    t,
                )
                or re.match(r"^\s*(?:consulta\s+|ver\s+|buscar\s+)?potreros?\s+[a-z0-9\s\-]+$", t)
            )
            nom_pot = extraer_nombre_potrero(texto)
            if (es_consulta_potrero and nom_pot) or (nom_pot and not tag):
                return self._animales_en_potrero(nom_pot)
        # Ficha directa por arete o nombre corto (ej. "N069", "JA26", "patricia", "47")
        if tag and len(t.split()) <= 2 and not re.search(r"\b(?:pari|murio|insemin|celo|peso|retiro|potrero|foto|total|inventario|vacas|toros|terneros|novillas)\b", t):
            return self._historial(tag)

        # Fallback: consulta por nombre de potrero sin la palabra "potrero" (ej. "cuantos hay en olegario 1")
        if re.search(r"\b(?:que\s+vacas?|que\s+animales?|cuantas?|cuantos?|hay|estan?|est[aá]n|listar|mostrar)\b", t):
            campo_pot = self._potrero_mencionado(t)
            if campo_pot:
                return self._animales_en_potrero(campo_pot)

        # Si el mensaje es solo el nombre exacto de un potrero (ej. "olegario 1" o "olegario 1?" )
        if len(t.split()) <= 3:
            t_clean = re.sub(r"[?!.,;:¿¡]+$", "", t.strip())
            potreros = self.db.query("SELECT nombre, codigo FROM potreros")
            for p in potreros:
                for campo in (p["nombre"], p["codigo"]):
                    if not campo:
                        continue
                    for var in _potrero_variantes(normalizar(campo)):
                        if var and var == t_clean:
                            return self._animales_en_potrero(campo)
        if re.search(r"\bfoto[s]?\b|\bimagen(?:es)?\b", t):
            return self._fotos(tag)
        if re.search(r"\bpari[oó]\b|\bparto\b", t):
            return self._ultimo_parto(tag)
        if tag and len(t.split()) <= 3 and not re.search(r"\b(?:pari|murio|insemin|celo|peso|retiro|potrero|foto)\b", t):
            return self._historial(tag)
        return None

    # Palabras que no identifican un potrero al buscarlo por parecido: si no,
    # "cuántas vacas hay en ordeño" caía en un potrero viejo "VACAS TODA LECHE".
    _PALABRAS_GENERICAS_POTRERO = {
        "potrero", "potreros", "corral", "lote", "del", "los", "las",
        "vacas", "vaca", "toros", "terneros", "terneras", "novillas", "novillos",
        "animales", "ganado", "leche", "lecheras", "ordeno", "secas", "paridas",
        "hembras", "machos", "cuantas", "cuantos",
    }

    def _potrero_mencionado(self, t: str) -> str | None:
        """Busca si el texto normalizado menciona el nombre o código de un
        potrero registrado, sin exigir la palabra 'potrero' delante ni el
        nombre completo (ej. 'donde olegario' -> OLEGARIO I, 'en el corral
        santa martha' -> CORRAL SANTAMART, aunque el dato en SG venga
        abreviado/truncado)."""
        palabras_texto = [w for w in t.split() if len(w) >= 4]
        if not palabras_texto:
            return None
        # Solo potreros reales: los códigos viejos del import (legacy) no son
        # inventario presente y la respuesta diría que "no existen".
        potreros = self.db.query(f"SELECT nombre, codigo FROM potreros WHERE {SQL_POTRERO_REAL}")
        mejor_campo = None
        mejor_score = 0.0
        for p in potreros:
            for campo in (p["nombre"], p["codigo"]):
                if not campo:
                    continue
                campo_norm = normalizar(campo).strip()
                for var in _potrero_variantes(campo_norm):
                    if var and re.search(rf"\b{re.escape(var)}\b", t):
                        return campo  # coincidencia exacta del nombre completo: no hace falta seguir buscando

                palabras_pot = [w for w in campo_norm.split() if w not in self._PALABRAS_GENERICAS_POTRERO and len(w) >= 5]
                if not palabras_pot:
                    continue
                coincidencias = sum(
                    1 for w in palabras_pot
                    if any(w in wt or wt in w for wt in palabras_texto)
                )
                if coincidencias == 0:
                    continue
                score = coincidencias / len(palabras_pot)
                if score > mejor_score:
                    mejor_campo, mejor_score = campo, score
        return mejor_campo if mejor_score >= 0.5 else None

    def _ayuda_instalar_app(self) -> str:
        return (
            "📲 <b>Cómo Instalar Bitácora JA como App en tu Celular o PC:</b>\n\n"
            "Bitácora JA funciona como una aplicación nativa completa con icono oficial y pantalla completa:\n\n"
            "🤖 <b>En Android (Chrome / Brave / Edge):</b>\n"
            "1. Toca el botón verde <b>[ 📲 Instalar App ]</b> en la barra superior o en la pantalla de PIN.\n"
            "2. O toca los <b>tres puntos (⋮)</b> del navegador y elige <i>'Instalar aplicación'</i> o <i>'Agregar a la pantalla principal'</i>.\n"
            "3. Confirma tocando <b>Instalar</b>. ¡Quedará con el logo de Ganadería JA!\n\n"
            "🍏 <b>En iPhone / iPad (Safari iOS):</b>\n"
            "1. Toca el botón <b>Compartir (⎋)</b> en la barra inferior de Safari.\n"
            "2. Desliza hacia abajo y elige <b>'Agregar a la pantalla de inicio' (➕)</b>.\n"
            "3. Toca <b>Agregar</b> arriba a la derecha.\n\n"
            "💻 <b>En PC (Chrome / Edge):</b>\n"
            "• Haz clic en el icono de instalación en la barra de direcciones o en el botón superior.\n\n"
            "<i>Ventaja: Abre a pantalla completa sin barra de navegador, guarda datos en potrero sin internet y se actualiza sola.</i>"
        )

    def _ayuda_modo_offline(self) -> str:
        return (
            "📶 <b>Cómo Funciona el Modo Sin Conexión (Offline en Potrero):</b>\n\n"
            "La aplicación está diseñada para trabajar en potreros profundos sin señal celular:\n\n"
            "1. <b>Guardado en Cola Local:</b> Al registrar un pesaje, parto, tratamiento, traslado o muerte sin internet, el sistema lo guarda de inmediato en la memoria de tu celular (IndexedDB).\n"
            "2. <b>Indicador de Conexión:</b> En la barra superior verás el icono de nube con el número de eventos pendientes por subir.\n"
            "3. <b>Sincronización Automática:</b> En cuanto el teléfono vuelve a tener señal 4G o WiFi en la casa/oficina, todos los eventos se envían automáticamente al servidor central.\n"
            "4. <b>Sincronización Manual:</b> Puedes tocar el botón de la nube en la barra superior en cualquier momento para forzar el envío."
        )

    def _ayuda_manga_pesaje(self) -> str:
        return (
            "⚖️ <b>Cómo Usar el Modo Manga de Corral:</b>\n\n"
            "Diseñado para pesaje continuo y tratamientos en serie en el corral:\n\n"
            "1. <b>Pestaña 'Manga Corral':</b> Entra desde la barra de navegación inferior.\n"
            "2. <b>Pesaje Rápido:</b> Digita el tag/arete o escanéalo con bastón RFID. Digita el peso en kg y pulsa <b>Guardar Pesaje</b>.\n"
            "3. <b>Cálculo en Vivo de GMD:</b> La pantalla te muestra al instante la Ganancia Media Diaria (g/día) comparada con el último pesaje y un semáforo (verde=ganando peso, rojo=perdiendo peso).\n"
            "4. <b>Tratamiento en Lote:</b> En la sección inferior puedes seleccionar un potrero completo y aplicar un medicamento a todos los animales con un solo clic, calculando los días de retiro de leche y carne."
        )

    def _ayuda_general_sistema(self) -> str:
        return (
            "🐮 <b>Asistente de Campo · Ganadería JA</b>\n\n"
            "Puedes consultarme sobre cualquier tema de la finca:\n\n"
            "• <b>Animales & Fichas:</b> <i>'¿en qué potrero está la 47?'</i>, <i>'¿cuándo parió patricia?'</i>, <i>'¿quién es la madre de la 26?'</i>\n"
            "• <b>Inventario & Hato:</b> <i>'¿cuántas vacas hay en ordeño?'</i>, <i>'¿cuánto ganado hay en Guayabal?'</i>, <i>'total hato'</i>\n"
            "• <b>Sanidad & Retiro:</b> <i>'¿qué animales están en retiro de leche?'</i>, <i>'¿la vaca 47 tiene retiro?'</i>\n"
            "• <b>Pasturas & Voisin:</b> <i>'¿qué potreros tienen más reposo?'</i>, <i>'¿qué potreros están ocupados?'</i>\n"
            "• <b>Uso de la App:</b> <i>'¿cómo instalo la app?'</i>, <i>'¿cómo funciona sin internet?'</i>, <i>'¿cómo pesar en manga?'</i>, <i>'¿cómo rectificar chapeta?'</i>"
        )

    def _ayuda_rectificar_chapeta(self) -> str:
        return (
            "🏷️ <b>Rectificación de Chapetas / Aretes (Exclusivo Propietario / OWNER)</b>\n\n"
            "Si en el potrero leyeron o anotaron mal una chapeta (ej. registraron <b>JA83</b> pero la vaca era realmente <b>JA88</b>), "
            "el Propietario puede rectificarla sin perder ningún evento registrado:\n\n"
            "📱 <b>Desde la PWA (Celular o PC):</b>\n"
            "1. Busca y abre la Ficha del animal equivocado (ej. <code>JA83</code>).\n"
            "2. En la cabecera de la ficha, toca el botón amarillo <b>[🏷️ Rectificar Chapeta]</b>.\n"
            "3. Escribe el número correcto (ej. <code>JA88</code>) y presiona Confirmar.\n"
            "• Si <code>JA88</code> no existía, se renombra conservando el 100% de su historial.\n"
            "• Si <code>JA88</code> ya existía en el inventario, el sistema te preguntará si deseas <b>fusionar</b> todos los eventos hacia dicho animal y retirar el registro erróneo.\n\n"
            "💬 <b>Desde Telegram:</b>\n"
            "Envía: <code>/renombrar_animal JA83 JA88</code> (o con <code>--fusionar</code> si ya existe)."
        )

    def _ayuda(self, texto: str = "") -> str:
        t = texto.strip() if texto else ""
        if t:
            return f"❓ No entendí \"{t}\".\n\n¿Querías alguna de estas?"
        return "❓ No entendí la consulta.\n\n¿Querías alguna de estas?"

    def preguntas_sugeridas(self) -> list[str]:
        """Botones bajo la respuesta: ejemplos si no se entendió, o por dónde
        seguir según lo que se acaba de contestar."""
        return self._siguientes_preguntas() if self.entendida else list(SUGERENCIAS)

    def sugerencias_fallback(self, texto: str = "") -> list[tuple[str, str]]:
        """Devuelve una lista de tuplas (texto_boton, callback_data) con opciones recomendadas."""
        return [
            ("🐄 Inventario", "cmd:inventario"),
            ("📋 Historial", "cmd:historial"),
            ("❓ Comandos", "cmd:ayuda"),
        ]

    def _tag_de(self, animal_id) -> str:
        row = self.db.query_one("SELECT tag FROM animales WHERE id_animal = ?", (animal_id,))
        return row["tag"] if row else str(animal_id)
