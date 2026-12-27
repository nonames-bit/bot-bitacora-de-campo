"""Mixin de preguntas sobre lo que pasó en la finca: último/primero, cuántos,
cuánta plata, a quién se vendió, de qué murió, qué se registró ayer, y
comparaciones del hato ("la vaca más vieja", "la que más pare").

Toda pregunta de eventos se reduce a una *consulta* (dict pequeño y validado):

    {"evento": "VENTA", "operacion": "ultimo|primero|resumen|dinero",
     "n": 1, "desde": iso, "hasta": iso, "etiqueta": "este año (2026)",
     "sexo": "hembra|macho", "crias": bool, "tag": "V055"}

La arman las reglas de este módulo o, si no entienden, la IA
(``src/llm/consultas.py``). La respuesta SIEMPRE sale de la base con el mismo
código: la IA interpreta la pregunta pero nunca escribe un dato. La consulta
también es la memoria del chat: "¿y las hembras?" cambia solo un campo de la
consulta anterior.

Son consultas históricas: incluyen animales vendidos o muertos. Lo que habla
del hato presente (más vieja, más pesado) filtra ``estado = 'ACTIVO'``."""
from __future__ import annotations

import re
from datetime import date, timedelta

from ...utils import iso, normalizar, to_date
from ..dashboard_data import GRUPOS_EVENTOS, eventos_finca
from ..tareas import datos_tareas
from .helpers import RE_MES_NOMBRE, RE_TIENE_PERIODO, _fmt_es_co, formatear_edad_zootecnica

# evento -> (icono, singular, plural, verbo para un animal, patrón en texto normalizado)
EVENTOS: dict[str, tuple[str, str, str, str, str]] = {
    "VENTA": ("💰", "venta", "ventas", "se vendió", r"\bvend(?:i|e|imos|ieron|io|id[oa]s?)\b|\bventas?\b"),
    "COMPRA": ("🛒", "compra", "compras", "se compró", r"\bcompr(?:o|as?|amos|aron|e|ad[oa]s?)\b"),
    "MUERTE": ("⚰️", "muerte", "muertes", "murió", r"\bmuert[oae]s?\b|\bmuri(?:o|eron)\b|\bmortalidad\b|\bfalleci"),
    "PARTO": ("🍼", "parto", "partos", "parió",
              r"\bpari(?:o|eron|d[oa]s?)\b|\bpartos?\b|\bnaci(?:o|eron|d[oa]s?|mientos?)\b"),
    "SERVICIO": ("🐂", "servicio", "servicios", "fue servida",
                 r"\binsemina(?:cion|ciones|d[ao]s?|ron|mos)\b|\binsemino\b|\bservicios?\b|\bservidas?\b|\bmontas?\b"),
    "PALPACION": ("🔎", "palpación", "palpaciones", "fue palpada", r"\bpalpa(?:cion|ciones|d[ao]s?|ron|mos)\b|\bpalpo\b"),
    "TRATAMIENTO": ("💉", "tratamiento", "tratamientos", "fue tratada", r"\btratamientos?\b|\btratad[oa]s?\b|\btrataron\b|\bpurgaron\b|\bcuraron\b"),
    "PESAJE": ("⚖️", "pesaje", "pesajes", "se pesó", r"\bpesajes?\b|\bpesad[oa]s?\b|\bpesaron\b"),
    "TRASLADO": ("🚚", "traslado", "traslados", "se movió", r"\btraslad"),
    "DESTETE": ("🐮", "destete", "destetes", "se destetó", r"\bdestet(?:es?|o|ad[oa]s?|aron|amos)\b"),
    "SECADO": ("🥛", "secado", "secados", "se secó", r"\bsecad[oa]s?\b|\bsecaron\b"),
    "CELO": ("🔥", "celo", "celos", "estuvo en celo", r"\bcelos?\b"),
}
OPERACIONES = ("ultimo", "primero", "resumen", "dinero")
_SOLO_HEMBRAS = ("SERVICIO", "PALPACION", "CELO", "SECADO")
_MAX_LISTA = 15

# "último mes", "últimos 3 meses" son un periodo, no "el último evento".
_RE_ULTIMO = re.compile(
    r"\bultim[oa]s?\b(?!\s+(?:\d+\s+)?(?:dias?|mes(?:es)?|semanas?|anos?)\b)|\bmas\s+recientes?\b|\brecien\b")
_RE_PRIMERO = re.compile(r"\bprimer[oa]?s?\b")
_RE_DINERO = re.compile(
    r"\bcuant[oa]\s+(?:plata|dinero|se\s+vendio|vendimos|nos\s+entro|entro|sum|val|cost)|\bplata\b|\bdinero\b"
    r"|\bprecio\b|\bingresos?\s+por\s+venta|\ben\s+cuanto\b|\bpor\s+cuanto\b")
# Pregunta por lo que falta hacer, no por lo que pasó.
_RE_PENDIENTE = re.compile(
    r"\bpendientes?\b|\bprogramad|\bproxim|\bdeb(?:o|e|en|emos|ian?)\b|\btocan?\b|\bfaltan?\b|\bhay\s+que\b"
    r"|\bvan\s+a\b|\bva\s+a\b|\bpara\b|\bpor\s+\w+[aei]r\b|\besperad|\blist[oa]s?\b|\bsin\b|\bpotrero")
_RE_HEMBRA = re.compile(r"\bvacas?\b|\bhembras?\b|\bnovillas?\b|\bterneras?\b|\bbecerras?\b")
_RE_MACHO = re.compile(r"\btoros?\b|\bmachos?\b|\bnovillos?\b|\btoretes?\b|\bterneros?\s+machos?\b")
_RE_CRIAS = re.compile(r"\bterner|\bcrias?\b|\bbecerr")

# Preguntas que piden un animal; si no lo dicen, es el de la respuesta anterior.
_RE_DE_UN_ANIMAL = re.compile(
    r"\bedad\b|\bcuando\s+(?:nacio|pario|murio|se\s+(?:vendio|murio|insemino|movio))\b|\b(?:pesa|peso)\b|\bdonde\s+esta\b"
    r"|\bque\s+potrero\b|\b(?:madre|mama|padre|papa)\b|\bhistorial\b|\bficha\b|\blleva\b.*\bparida\b"
    r"|\bcuant[oa]s\s+(?:crias|partos|hij[oa]s)\s+(?:tiene|tuvo|ha)\b|\bquien\s+l[ao]\s+compro\b|\btiene\s+retiro\b")

_SALUDO = re.compile(r"(?:hola|buen(?:os|as)?(?:\s+(?:dias|tardes|noches))?|que\s+mas|saludos|quiubo)(?:\s+\w+)?")
_GRACIAS = re.compile(r"(?:muchas\s+|ok\s+|listo\s+)?gracias|ok|listo|vale|perfecto|excelente")

SUGERENCIAS = (
    "¿Cuál fue la última vaca que parió?",
    "¿Cuántos animales se vendieron este año?",
    "¿Qué se registró esta semana?",
    "¿Qué vacas hay para palpar?",
)

_SQL = {
    # Los movimientos de una vaca con su cría quedan como dos ventas.
    "VENTA": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, e.precio, "
             "e.procedencia_destino AS detalle, e.notas, e.id FROM movimientos e "
             "JOIN animales a ON a.id_animal = e.animal_id WHERE UPPER(e.tipo_movimiento) = 'VENTA'",
    "MUERTE": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, NULL AS precio, "
              "e.causa_presunta AS detalle, e.notas, e.id FROM muertes e "
              "JOIN animales a ON a.id_animal = e.animal_id WHERE 1=1",
    # Sin abortos ni otras pérdidas, ni partos importados donde la cría es la misma vaca.
    "PARTO": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, e.sexo_cria AS sexo, NULL AS fecha_nacimiento, "
             "NULL AS precio, c.tag AS cria, e.sexo_cria, e.estado_cria, NULL AS detalle, e.notas, e.id FROM partos e "
             "JOIN animales a ON a.id_animal = e.vaca_id LEFT JOIN animales c ON c.id_animal = e.id_cria "
             "WHERE UPPER(COALESCE(e.tipo_evento, 'PARTO')) IN ('PARTO', 'GEMELAR') "
             "AND (e.id_cria IS NULL OR e.id_cria != e.vaca_id)",
    "SERVICIO": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, NULL AS precio, "
                "TRIM(COALESCE(e.tipo_servicio, '') || ' ' || COALESCE(e.toro_pajilla, '')) AS detalle, "
                "NULL AS notas, e.id FROM servicios e JOIN animales a ON a.id_animal = e.vaca_id WHERE 1=1",
    "PALPACION": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, NULL AS precio, "
                 "e.resultado AS detalle, NULL AS notas, e.id FROM diagnosticos_gestacion e "
                 "JOIN animales a ON a.id_animal = e.vaca_id WHERE 1=1",
    "TRATAMIENTO": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, NULL AS precio, "
                   "TRIM(COALESCE(e.producto, '') || ' ' || COALESCE(e.dosis, '')) AS detalle, "
                   "NULL AS notas, e.id FROM tratamientos e JOIN animales a ON a.id_animal = e.animal_id WHERE 1=1",
    "PESAJE": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, NULL AS precio, "
              "REPLACE(ROUND(e.peso_kg, 1) || ' kg', '.0 kg', ' kg') AS detalle, NULL AS notas, e.id FROM pesajes e "
              "JOIN animales a ON a.id_animal = e.animal_id WHERE e.peso_kg IS NOT NULL",
    "TRASLADO": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, NULL AS precio, "
                "COALESCE(po.nombre, 'sin dato') || ' → ' || COALESCE(pd.nombre, 'sin dato') AS detalle, "
                "NULL AS notas, e.id FROM traslados e JOIN animales a ON a.id_animal = e.animal_id "
                "LEFT JOIN potreros po ON po.id = e.potrero_origen "
                "LEFT JOIN potreros pd ON pd.id = e.potrero_destino WHERE 1=1",
    "SECADO": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, NULL AS precio, "
              "e.motivo AS detalle, e.notas, e.id FROM secados e JOIN animales a ON a.id_animal = e.animal_id WHERE 1=1",
    "CELO": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, NULL AS precio, "
            "e.am_pm AS detalle, e.notas, e.id FROM celos e JOIN animales a ON a.id_animal = e.vaca_id WHERE 1=1",
    # Mismo origen que _destetes_periodo: el pesaje con evento DESTETE.
    "DESTETE": "SELECT e.fecha, a.id_animal, a.tag, a.nombre, a.sexo, a.fecha_nacimiento, NULL AS precio, "
               "CASE WHEN e.peso_kg IS NOT NULL THEN REPLACE(ROUND(e.peso_kg, 1) || ' kg', '.0 kg', ' kg') END AS detalle, "
               "NULL AS notas, e.id FROM pesajes e JOIN animales a ON a.id_animal = e.animal_id "
               "WHERE UPPER(e.evento) = 'DESTETE'",
}
_SQL["COMPRA"] = _SQL["VENTA"].replace("= 'VENTA'", "= 'COMPRA'")


def nombre_real(valor) -> bool:
    """False si en vez del comprador escribieron "NN", "x", "no sé"..."""
    return normalizar(str(valor or "")).strip(" .-_/") not in ("", "nn", "n n", "n.n", "n/n", "na", "n/a", "x", "xx", "no se", "desconocido", "sin nombre")


def _sexo_letra(valor) -> str:
    return str(valor or "").strip().lower()[:1]


def validar_consulta(d, hoy: date) -> dict | None:
    """Deja solo campos conocidos y bien formados. Lo que llega de la IA o del
    navegador (memoria del chat) pasa por aquí: nada de eso toca el SQL."""
    if not isinstance(d, dict):
        return None
    evento = str(d.get("evento") or "").strip().upper()
    if evento not in EVENTOS:
        return None
    operacion = str(d.get("operacion") or "resumen").strip().lower()
    c: dict = {"evento": evento, "operacion": operacion if operacion in OPERACIONES else "resumen"}
    try:
        c["n"] = max(1, min(int(d.get("n") or 1), _MAX_LISTA))
    except (TypeError, ValueError, OverflowError):
        c["n"] = 1
    for campo in ("desde", "hasta"):
        valor = d.get(campo)
        if isinstance(valor, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", valor) and to_date(valor):
            c[campo] = valor
    if c.get("desde") and c.get("hasta") and c["desde"] > c["hasta"]:
        c["desde"], c["hasta"] = c["hasta"], c["desde"]
    if c.get("desde") or c.get("hasta"):
        c.setdefault("desde", "0001-01-01")
        c.setdefault("hasta", iso(hoy))
        etiqueta = re.sub(r"[<>&\n]", "", str(d.get("etiqueta") or ""))[:60].strip()
        c["etiqueta"] = etiqueta or f"entre {c['desde']} y {c['hasta']}"
    # Servicios, palpaciones, celos y secados siempre son de hembras: no filtra nada.
    if d.get("sexo") in ("hembra", "macho") and evento not in _SOLO_HEMBRAS:
        c["sexo"] = d["sexo"]
    if d.get("crias") is True:
        c["crias"] = True
    tag = d.get("tag")
    if isinstance(tag, (str, int)) and not isinstance(tag, bool) and re.fullmatch(r"[\w\- ]{1,30}", str(tag).strip()):
        c["tag"] = str(tag).strip()
    return c


class EventosQueryMixin:
    """Requiere self.db, self.hoy, self.ver_precios y self.contexto (ver QueryEngine)."""

    # ------------------------------------------------------------------ #
    # De la pregunta a la consulta
    # ------------------------------------------------------------------ #
    def _animal_mencionado(self, t: str, tag: str | None) -> str | None:
        """Arete realmente registrado en la pregunta, por número o por nombre
        propio ("bruno"). Un arete con dígitos que no existe se devuelve igual
        para poder decir que no está registrado."""
        if tag and tag.isdigit() and re.search(rf"\b{tag}\s+(?:anos?|mes(?:es)?|semanas?|dias?|kg|kilos?|litros?)\b", t):
            return None  # "más de 10 años" no es el arete 10
        if tag and any(c.isdigit() for c in tag):
            if not re.fullmatch(r"20\d\d", tag) or self.db.resolve_animal(tag) is not None:
                aid = self.db.resolve_animal(tag)
                fila = self.db.get_animal(aid) if aid is not None else None
                return fila["tag"] if fila else tag
            return None
        genericas = {"vaca", "toro", "ternero", "ternera", "novilla", "animal", "ultima", "ultimo", "leche", "venta"}
        for a in self.db.query(
            "SELECT tag, nombre FROM animales WHERE nombre IS NOT NULL AND TRIM(nombre) != '' "
            "ORDER BY CASE WHEN estado = 'ACTIVO' THEN 0 ELSE 1 END, LENGTH(nombre) DESC"
        ):
            nombre = normalizar(a["nombre"]).strip()
            if len(nombre) >= 4 and nombre not in genericas and not nombre.isdigit() \
                    and nombre not in RE_MES_NOMBRE and re.search(rf"\b{re.escape(nombre)}\b", t):
                return a["tag"]
        return None

    @staticmethod
    def _evento_en(t: str) -> str | None:
        """El evento que nombra la pregunta; el primero que aparezca en el texto."""
        mejor = None
        for clave, (_i, _s, _p, _v, patron) in EVENTOS.items():
            m = re.search(patron, t)
            if m and (mejor is None or m.start() < mejor[0]):
                mejor = (m.start(), clave)
        return mejor[1] if mejor else None

    def _filtros_en(self, t: str, evento: str) -> dict:
        """Sexo, crías y periodo que menciona el texto."""
        f: dict = {}
        if evento == "PARTO":
            # En un parto "vacas" es la madre; el sexo es el de la cría.
            if re.search(r"\bhembras?\b|\bterneras?\b|\bbecerras?\b", t):
                f["sexo"] = "hembra"
            elif re.search(r"\bmachos?\b", t):
                f["sexo"] = "macho"
        elif evento not in _SOLO_HEMBRAS:
            if _RE_MACHO.search(t):
                f["sexo"] = "macho"
            elif _RE_HEMBRA.search(t):
                f["sexo"] = "hembra"
            if _RE_CRIAS.search(t):
                f["crias"] = True
        if re.search(RE_TIENE_PERIODO, t):
            rango = self._rango_periodo(t)
            if rango:
                f["desde"], f["hasta"], f["etiqueta"] = rango
        return f

    def _interpretar_evento(self, t: str, tag: str | None) -> dict | None:
        """Consulta de eventos por reglas, o None si la pregunta no es de este
        tipo o ya la responde bien otra rama (partos o ventas de un periodo)."""
        evento = self._evento_en(t)
        if not evento and _RE_CRIAS.search(t) and _RE_ULTIMO.search(t):
            evento = "PARTO"  # "las últimas crías"
        if not evento or _RE_PENDIENTE.search(t):
            return None
        animal = self._animal_mencionado(t, tag)
        ultimo, primero = _RE_ULTIMO.search(t), _RE_PRIMERO.search(t)
        # "vacas paridas", "terneros destetados" sin más: estado del hato, no evento.
        c: dict = {"evento": evento, "operacion": "resumen", **self._filtros_en(t, evento)}
        if animal:
            # El resto de preguntas de un animal puntual ya tienen su rama.
            if evento not in ("VENTA", "COMPRA", "MUERTE"):
                return None
            if evento == "COMPRA" and re.search(r"\bquien\b", t):
                evento = "VENTA"  # "¿quién compró la V06?" pregunta por la venta
            return {"evento": evento, "operacion": "resumen", "tag": animal}
        if tag and any(ch.isdigit() for ch in tag) and not re.fullmatch(r"20\d\d", tag):
            return None
        if ultimo or primero:
            m = re.search(r"\b(?:ultim[oa]s|primer[oa]s)\s+(\d{1,2})\b|\b(\d{1,2})\s+(?:ultim[oa]s|primer[oa]s)\b", t)
            n = int(m.group(1) or m.group(2)) if m else (10 if re.search(r"\bultim[oa]s\b|\bprimer[oa]s\b", t)
                                                          and not re.search(r"\bde\s+ultimas\b", t) else 1)
            if n > 1 and not m and evento in ("PALPACION", "TRATAMIENTO"):
                return None  # tienen su propio listado
            # "la última vaca que parió": aquí "vaca" es la madre o el sujeto, no un filtro,
            # salvo en ventas, compras y muertes.
            c.update(operacion="ultimo" if ultimo else "primero", n=max(1, min(n, _MAX_LISTA)))
            return c
        if evento in ("VENTA", "COMPRA") and _RE_DINERO.search(t):
            return {**c, "operacion": "dinero"}
        pregunta = re.search(r"\bcuant|\bque\b|\bcual|\bhay\b|\bhubo\b|\bhan?\b|\bquien|\btotal\b|\blista|\bmuestr|\bdame\b", t)
        sustantivo = len(t.split()) <= 3 and re.search(
            rf"\b(?:{EVENTOS[evento][2].replace('ó', 'o')}|{EVENTOS[evento][1].replace('ó', 'o')})\b", normalizar(t))
        sustantivo = sustantivo or (len(t.split()) <= 3 and re.search(r"\b(?:vendid|comprad|muert)[oa]s\b", t))
        if evento in ("VENTA", "COMPRA", "MUERTE"):
            return c if (pregunta or c.get("desde") or sustantivo) else None
        if evento == "PARTO":
            if c.get("desde"):
                return c
            pasado = re.search(r"\bpartos\b|\bnacimientos\b", t)
            return c if pasado and (pregunta or sustantivo) else None
        if evento in ("DESTETE", "TRASLADO"):
            return None  # sus ramas ya cubren conteos y periodos
        return c if c.get("desde") and (pregunta or sustantivo or len(t.split()) <= 6) else None

    def _con_memoria(self, texto: str, t: str, tag: str | None, anterior) -> tuple[str, dict | None]:
        """Resuelve preguntas que siguen a la anterior ("¿y el mes pasado?",
        "¿y las hembras?", "¿y la V060?"). Devuelve (texto, consulta)."""
        if not isinstance(anterior, dict):
            return texto, None
        limpio = re.sub(r"[?!.,;:¿¡]", "", t).strip()
        if len(limpio.split()) > 8:
            return texto, None
        sigue = bool(re.match(r"y\b|e\b|pero\b|ahora\b|tambien\b", limpio))
        previa = validar_consulta(anterior.get("consulta"), self.hoy)
        texto_prev = str(anterior.get("texto") or "")[:200]
        resto = re.sub(r"^(?:y|e|pero|ahora|tambien)\s+", "", limpio)
        animal = self._animal_mencionado(limpio, tag)
        evento = self._evento_en(limpio)
        if animal and sigue and not evento and len(resto.split()) <= 4 and texto_prev:
            # "¿cuándo parió la V01?" -> "¿y la V02?": misma pregunta, otro animal.
            mencion = anterior.get("mencion")
            if previa and previa.get("tag"):
                return texto, {**previa, "tag": animal}
            if isinstance(mencion, str) and mencion:
                base = normalizar(texto_prev)
                nuevo = re.sub(rf"(?<!\w){re.escape(normalizar(mencion)[:40])}(?!\w)", lambda _m: animal, base)
                if nuevo != base:
                    return nuevo, None
            return texto, None
        tag_prev = anterior.get("tag")
        if not animal and isinstance(tag_prev, str) and _RE_DE_UN_ANIMAL.search(limpio) \
                and not _RE_ULTIMO.search(limpio) and not re.search(r"\b(?:vacas|animales|toros|terneros|terneras|novillas|potreros)\b", limpio) \
                and not re.search(r"\d", limpio) and self.db.resolve_animal(tag_prev[:40]) is not None:
            # "¿cuál fue la última parida?" -> "¿qué edad tiene?"
            return f"{resto} la {tag_prev[:40]}", None
        if not previa and not animal and sigue and texto_prev and re.search(RE_TIENE_PERIODO, resto) \
                and len(re.sub(RE_TIENE_PERIODO, "", resto).split()) <= 2:
            # "¿cuánto gastamos este mes?" -> "¿y el mes pasado?": misma pregunta, otro periodo.
            base = re.sub(r"[?!.,;:¿¡]", "", re.sub(RE_TIENE_PERIODO, " ", normalizar(texto_prev)))
            return re.sub(r"\s+", " ", f"{re.sub(r'(?:[ ]+(?:en|de|del|el|la))+ *$', '', base).strip()} {resto}"), None
        if not previa or animal:
            return texto, None
        f = self._filtros_en(limpio, evento or previa["evento"])
        ult, pri, plata = _RE_ULTIMO.search(limpio), _RE_PRIMERO.search(limpio), _RE_DINERO.search(limpio)
        solo_filtro = bool(re.fullmatch(
            r"(?:(?:y|e|en|de|del|el|la|los|las|cuant[oa]s|cual(?:es)?|que|fue|fueron|solo|solamente|son|eran|hubo|mes|ano"
            r"|vacas?|toros?|hembras?|machos?|terner[oa]s?|crias?|novill[oa]s?|animales)\s*)*", limpio))
        if not (sigue or (solo_filtro and not re.search(r"\bhay\b|\btengo\b|\btenemos\b", limpio) and f)):
            return texto, None
        if not (f or ult or pri or plata or evento):
            return texto, None
        nueva = {**previa, **f}
        if evento:
            nueva["evento"] = evento
        nueva.pop("tag", None)
        if ult or pri:
            nueva.update(operacion="ultimo" if ult else "primero", n=1)
        elif plata and nueva["evento"] in ("VENTA", "COMPRA"):
            nueva["operacion"] = "dinero"
        elif f.get("desde") and previa["operacion"] in ("ultimo", "primero"):
            nueva["operacion"] = "resumen"
        elif re.search(r"\bcuant", limpio):
            nueva["operacion"] = "resumen"
        return texto, validar_consulta(nueva, self.hoy)

    # ------------------------------------------------------------------ #
    # De la consulta a la respuesta
    # ------------------------------------------------------------------ #
    def _filas_evento(self, c: dict) -> list[dict]:
        """Eventos de la consulta, del más reciente al más viejo."""
        sql, params = _SQL[c["evento"]], []
        sql += " AND e.fecha IS NOT NULL AND substr(e.fecha, 1, 10) >= ? AND substr(e.fecha, 1, 10) <= ?"
        params += [c.get("desde") or "0001-01-01", min(c.get("hasta") or iso(self.hoy), iso(self.hoy))]
        if c.get("tag"):
            sql += " AND a.id_animal = ?"
            params.append(self.db.resolve_animal(c["tag"]) or -1)
        filas = [dict(f) for f in self.db.query(sql + " ORDER BY substr(e.fecha, 1, 10) DESC, e.id DESC", tuple(params))]
        if c.get("sexo"):
            filas = [f for f in filas if _sexo_letra(f["sexo"]) == c["sexo"][0]]
        if c.get("crias") and c["evento"] != "PARTO":
            filas = [f for f in filas if self._era_cria(f)]
        for f in filas:
            f["fecha"] = str(f["fecha"])[:10]
            # Ventas y muertes importadas de SG sin fecha llevan la de la importación.
            f["aprox"] = str(f.get("notas") or "").startswith("Fecha aproximada")
        return filas

    def _bajas_sin_registro(self, c: dict) -> int:
        """Animales marcados VENDIDO o MUERTO que no tienen el evento (sin
        fecha): cuentan en el total histórico, no en un periodo."""
        estado, tabla = {"VENTA": ("VENDIDO", "movimientos"), "MUERTE": ("MUERTO", "muertes")}.get(c["evento"], ("", ""))
        if not estado or c.get("desde") or c.get("tag") or c.get("crias"):
            return 0
        sql = (f"SELECT COUNT(*) n FROM animales a WHERE UPPER(a.estado) = ? AND NOT EXISTS (SELECT 1 FROM {tabla} e "
               "WHERE e.animal_id = a.id_animal AND e.fecha IS NOT NULL"
               + (" AND UPPER(e.tipo_movimiento) = 'VENTA')" if tabla == "movimientos" else ")"))
        params = [estado]
        if c.get("sexo"):
            sql += " AND UPPER(a.sexo) LIKE ?"
            params.append(c["sexo"][0].upper() + "%")
        fila = self.db.query_one(sql, tuple(params))
        return int(fila["n"]) if fila else 0

    @staticmethod
    def _era_cria(f: dict) -> bool:
        nac, fecha = to_date(f["fecha_nacimiento"]), to_date(f["fecha"])
        return bool(nac and fecha and 0 <= (fecha - nac).days < 365)

    def _hace(self, fecha: str) -> str:
        d = to_date(fecha)
        dias = (self.hoy - d).days if d else None
        if dias is None or dias < 0:
            return ""
        return "hoy" if dias == 0 else "ayer" if dias == 1 else f"hace {_fmt_es_co(dias)} días"

    def _detalle_evento(self, evento: str, f: dict) -> str:
        partes = []
        if evento == "PARTO":
            cria = " ".join(x for x in (f.get("sexo_cria"), f.get("cria")) if x)
            if cria:
                partes.append(f"cría {cria}")
            if str(f.get("estado_cria") or "").upper().startswith("MUERT"):
                partes.append("nació muerta")
        elif f.get("detalle") and (evento not in ("VENTA", "COMPRA") or nombre_real(f["detalle"])):
            partes.append(f"a {f['detalle']}" if evento == "VENTA" else str(f["detalle"]))
        if f.get("precio") and self.ver_precios:
            partes.append(f"${_fmt_es_co(int(round(f['precio'])))}")
        return " · ".join(partes)

    def _linea_evento(self, evento: str, f: dict) -> str:
        nom = f" ({f['nombre']})" if f["nombre"] else ""
        det = self._detalle_evento(evento, f)
        return f"• {f['fecha']}{' (fecha aprox.)' if f['aprox'] else ''} — {f['tag']}{nom}{' · ' + det if det else ''}"

    @staticmethod
    def _filtro_texto(c: dict) -> str:
        """" de hembras", " de crías macho"... para el título."""
        if c["evento"] == "PARTO":
            return f" con cría {c['sexo']}" if c.get("sexo") else ""
        if c.get("crias"):
            return " de crías" + (f" {c['sexo']}" if c.get("sexo") else "")
        return f" de {c['sexo']}s" if c.get("sexo") else ""

    def _responder_evento(self, c: dict) -> str:
        """Ejecuta una consulta validada y arma la respuesta."""
        self.contexto = {"consulta": c}
        icono, singular, plural, verbo, _ = EVENTOS[c["evento"]]
        periodo = f" {c['etiqueta']}" if c.get("etiqueta") else ""
        filas = self._filas_evento(c)
        filtro = self._filtro_texto(c)
        if c.get("tag"):
            return self._evento_de_animal(c, filas)
        if c["operacion"] == "dinero" and c["evento"] in ("VENTA", "COMPRA"):
            return self._dinero_evento(c, filas, filtro, periodo)
        # Los partos de un periodo ya tienen su listado con conteo por sexo.
        if c["evento"] == "PARTO" and c["operacion"] == "resumen" and c.get("desde") and not c.get("sexo"):
            return self._partos_periodo(c["desde"], c["hasta"], c["etiqueta"])
        sin_registro = self._bajas_sin_registro(c)
        if not filas and not (sin_registro and c["operacion"] == "resumen"):
            return f"{icono} No hay {plural}{filtro} registrad{'os' if plural in _MASCULINOS else 'as'}{periodo}."

        if c["operacion"] in ("ultimo", "primero"):
            # Una fecha aproximada (importación) no dice cuál fue la última.
            reales = [f for f in filas if not f["aprox"]]
            usar = reales or filas
            if c["operacion"] == "primero":
                usar = usar[::-1]
            n = min(c.get("n") or 1, len(usar))
            articulo = "l" if singular in ("parto", "servicio", "tratamiento", "pesaje", "traslado", "destete", "secado", "celo") else "a"
            cual = {"l": ("último", "primer"), "a": ("última", "primera")}[articulo][c["operacion"] == "primero"]
            if n > 1:
                cuales = {"último": "Últimos", "última": "Últimas", "primer": "Primeros", "primera": "Primeras"}[cual]
                lineas = [f"{icono} <b>{cuales} {n} {plural}{filtro}{periodo}:</b>"]
                return "\n".join(lineas + [self._linea_evento(c["evento"], f) for f in usar[:n]])
            f = usar[0]
            mismos = [x for x in usar if x["fecha"] == f["fecha"]]
            hace = self._hace(f["fecha"])
            cuando = f"{f['fecha']}" + (f" ({hace})" if hace else "")
            articulo_txt = "El" if articulo == "l" else "La"
            aprox = "\n<i>La fecha es aproximada: viene de la importación de Software Ganadero.</i>" if f["aprox"] else ""
            if len({x["tag"] for x in mismos}) > 1:
                lineas = [f"{icono} {articulo_txt} {cual} {singular}{filtro}{periodo} fue el <b>{cuando}</b>, con {len(mismos)} registros:"]
                lineas += [self._linea_evento(c["evento"], x) for x in mismos[:_MAX_LISTA]]
                if len(mismos) > _MAX_LISTA:
                    lineas.append(f"<i>... y {len(mismos) - _MAX_LISTA} más.</i>")
                return "\n".join(lineas) + aprox
            nom = f" ({f['nombre']})" if f["nombre"] else ""
            det = self._detalle_evento(c["evento"], f)
            self.contexto["tag"] = f["tag"]
            return (f"{icono} {articulo_txt} {cual} {singular}{filtro}{periodo} fue de <b>{f['tag']}{nom}</b>, "
                    f"el {cuando}.{chr(10) + det[:1].upper() + det[1:] + '.' if det else ''}{aprox}")

        raiz = {"VENTA": "vendid", "COMPRA": "comprad", "MUERTE": "muert"}.get(c["evento"])
        if raiz and not c.get("crias") and (c.get("sexo") or c["evento"] != "MUERTE"):
            titulo = {"hembra": f"Vacas {raiz}as", "macho": f"Machos {raiz}os"}.get(c.get("sexo"), f"Animales {raiz}os")
        elif c["evento"] == "PARTO" and filtro:
            titulo = f"Crías {c['sexo']} nacidas"
        else:
            titulo = f"{plural.capitalize()}{filtro}"
        if c.get("desde"):
            lineas = [f"{icono} {titulo}{periodo}: <b>{_fmt_es_co(len(filas))}</b>"]
        else:
            lineas = [f"{icono} {titulo} en total: <b>{_fmt_es_co(len(filas) + sin_registro)}</b>"]
            if sin_registro:
                lineas.append(f"<i>{_fmt_es_co(sin_registro)} sin fecha registrada: solo figura{'' if sin_registro == 1 else 'n'} "
                              "así en el inventario.</i>")
            reales = [f for f in filas if not f["aprox"]]
            anio = sum(1 for f in reales if f["fecha"][:4] == str(self.hoy.year))
            lineas.append(f"Este año ({self.hoy.year}): {anio}." + (" Lo más reciente:" if filas else ""))
            filas = reales or filas
        limite = _MAX_LISTA if c.get("desde") else 5
        lineas += [self._linea_evento(c["evento"], f) for f in filas[:limite]]
        if c.get("desde") and len(filas) > limite:
            lineas.append(f"<i>... y {len(filas) - limite} más.</i>")
        if c["evento"] in ("VENTA", "COMPRA") and c.get("desde") and self.ver_precios:
            total = sum(f["precio"] or 0 for f in filas)
            if total:
                sin = sum(1 for f in filas if not f["precio"])
                lineas.append(f"Total: <b>${_fmt_es_co(int(round(total)))}</b>" + (f" ({sin} sin precio anotado)" if sin else ""))
        aprox = sum(1 for f in filas if f["aprox"])
        if c.get("desde") and aprox:
            lineas.append(f"<i>{aprox} con fecha aproximada: vienen de Software Ganadero sin fecha exacta.</i>")
        return "\n".join(lineas)

    def _dinero_evento(self, c: dict, filas: list[dict], filtro: str, periodo: str) -> str:
        icono, _s, plural, _v, _ = EVENTOS[c["evento"]]
        if not self.ver_precios:
            return "🔒 Los valores de ventas y compras solo los ven el propietario y los administradores."
        if not filas:
            return f"{icono} No hay {plural}{filtro} registradas{periodo}."
        con = [f for f in filas if f["precio"]]
        n = f"{_fmt_es_co(len(filas))} {'animal' if len(filas) == 1 else 'animales'}"
        if not con:
            return f"{icono} Hay {n} en {plural}{filtro}{periodo}, pero ninguno tiene el precio anotado."
        total = sum(f["precio"] for f in con)
        lineas = [f"{icono} {plural.capitalize()}{filtro}{periodo}: <b>${_fmt_es_co(int(round(total)))}</b> ({n})"]
        if len(con) < len(filas):
            lineas.append(f"⚠️ {len(filas) - len(con)} sin precio anotado: el total real es mayor "
                          "(si se vendió la vaca con su cría, el precio puede estar en la vaca).")
        lineas += [self._linea_evento(c["evento"], f) for f in con[:10]]
        if len(con) > 10:
            lineas.append(f"<i>... y {len(con) - 10} más.</i>")
        return "\n".join(lineas)

    def _evento_de_animal(self, c: dict, filas: list[dict]) -> str:
        icono, singular, plural, verbo, _ = EVENTOS[c["evento"]]
        animal = self.db.get_animal(c["tag"])
        if not animal:
            return f"No encontré el animal {c['tag']}. Revise el arete."
        tag = animal["tag"]
        self.contexto["tag"] = tag
        nom = f" ({animal['nombre']})" if animal["nombre"] else ""
        if not filas:
            estado = str(animal["estado"] or "sin estado").lower()
            return f"{icono} {tag}{nom} no tiene {singular} registrad{'o' if plural in _MASCULINOS else 'a'}. Estado actual: {estado}."
        f = filas[0]
        hace = self._hace(f["fecha"])
        texto = f"{icono} <b>{tag}{nom}</b> {verbo} el <b>{f['fecha']}</b>{f' ({hace})' if hace else ''}."
        if f["aprox"]:
            texto += " La fecha es aproximada (importación de Software Ganadero)."
        if c["evento"] == "MUERTE":
            texto += f"\nCausa: {f['detalle'] or 'no se anotó'}."
        elif c["evento"] in ("VENTA", "COMPRA"):
            quien = "Comprador" if c["evento"] == "VENTA" else "Procedencia"
            texto += f"\n{quien}: {f['detalle'] if nombre_real(f['detalle']) else 'no se anotó'}."
            if self.ver_precios:
                texto += f"\nPrecio: {'$' + _fmt_es_co(int(round(f['precio']))) if f['precio'] else 'no se anotó'}."
        elif self._detalle_evento(c["evento"], f):
            texto += f"\n{self._detalle_evento(c['evento'], f)}."
        return texto

    # ------------------------------------------------------------------ #
    # Otras preguntas frecuentes
    # ------------------------------------------------------------------ #
    def _responder_general(self, t: str, tag: str | None) -> str | None:
        """Saludos, novedades de un periodo, edad, días de parida, crías de un
        animal y comparaciones del hato. None si no aplica."""
        limpio = re.sub(r"[?!.,;:¿¡]", "", t).strip()
        if _SALUDO.fullmatch(limpio) and self._animal_mencionado(limpio, tag) is None:
            return self._saludo()
        if _GRACIAS.fullmatch(limpio):
            return "👍 Con gusto. ¿Qué más necesita saber?"

        if re.search(r"\bque\s+(?:paso|se\s+hizo|se\s+registro|se\s+anoto|hicieron|registraron|anotaron|ha\s+pasado|hubo)\b"
                     r"|^(?:y\s+)?(?:hoy|ayer|antier|anteayer|(?:esta\s+)?semana(?:\s+pasada)?)$|\bnovedades\b|\bultimos\s+(?:eventos|registros)\b|\bactividad\b", limpio) \
                and not self._evento_en(limpio) and not self._animal_mencionado(limpio, tag):
            return self._novedades(limpio)

        if re.search(r"\bpara\s+(?:el\s+)?(?:servicio|servir)\b", limpio):
            return self._lista_tareas("servir") + self._aviso_reproduccion()

        r = self._comparar_hato(limpio)
        if r:
            return r

        if re.search(r"\bpromedio\b", limpio) and re.search(r"\bpes[oa]", limpio) and not self._animal_mencionado(limpio, tag):
            return self._peso_promedio(limpio)

        pide_edad = re.search(r"\bque\s+edad\b|\bedad\s+(?:de|tiene)\b|\bcuantos\s+(?:anos|meses)\s+tiene\b|\bcuando\s+nacio\b", limpio)
        pide_parida = re.search(r"\bdias?\b.*\bparid|\bhace\s+cuanto\b.*\bpari|\bcuanto\s+(?:hace|lleva)\b.*\bpari|\btiempo\b.*\bparida\b", limpio)
        pide_crias = re.search(r"\bcuant[oa]s\s+(?:crias?|hij[oa]s?|terner[oa]s?)\s+(?:ha\s+)?(?:tiene|tuvo|tenido|dejo|dio|dado|son\s+de|hay\s+de)\b"
                               r"|\b(?:hij[oa]s|crias)\s+de(?:l)?\b", limpio)
        if not (pide_edad or pide_parida or pide_crias):
            return None
        animal = self.db.get_animal(self._animal_mencionado(limpio, tag) or "")
        if not animal:
            return None
        self.contexto = {"tag": animal["tag"]}
        nom = f"{animal['tag']}" + (f" ({animal['nombre']})" if animal["nombre"] else "")
        if pide_edad:
            nac = to_date(animal["fecha_nacimiento"])
            if not nac:
                return f"🎂 {nom} no tiene fecha de nacimiento registrada."
            return f"🎂 <b>{nom}</b> tiene {formatear_edad_zootecnica(nac, self.hoy)}. Nació el {iso(nac)}."
        if pide_parida:
            p = self.db.ultimo_parto(animal["id_animal"])
            d = to_date(p["fecha"]) if p else None
            if not d:
                return f"🍼 {nom} no tiene partos registrados."
            return f"🍼 <b>{nom}</b> lleva <b>{_fmt_es_co((self.hoy - d).days)} días</b> de parida (parió el {iso(d)})."
        hijos = self.db.query(
            "SELECT tag, sexo, estado, fecha_nacimiento FROM animales WHERE (padre_id = ? OR madre_id = ?) AND id_animal != ? "
            "ORDER BY fecha_nacimiento DESC", (animal["id_animal"],) * 3)
        if not hijos:
            return f"🐮 {nom} no tiene crías registradas."
        activos = sum(1 for h in hijos if h["estado"] == "ACTIVO")
        m = sum(1 for h in hijos if _sexo_letra(h["sexo"]) == "m")
        h_ = sum(1 for h in hijos if _sexo_letra(h["sexo"]) == "h")
        lineas = [f"🐮 <b>{nom}: {len(hijos)} {'cría registrada' if len(hijos) == 1 else 'crías registradas'}</b> "
                  f"({h_} hembras, {m} machos; {activos} en la finca)"]
        lineas += [f"• {h['tag']} · {h['sexo'] or 'sin sexo'} · {str(h['fecha_nacimiento'] or 'sin fecha')[:10]}"
                   f" · {str(h['estado'] or 'sin estado').lower()}" for h in hijos[:_MAX_LISTA]]
        if len(hijos) > _MAX_LISTA:
            lineas.append(f"<i>... y {len(hijos) - _MAX_LISTA} más.</i>")
        return "\n".join(lineas)

    def _saludo(self) -> str:
        """Saludo con lo del día: lo registrado desde ayer y lo más pendiente."""
        self.contexto = {"tema": "saludo"}
        lineas = [f"👋 Hola{', ' + re.sub(r'[<>&]', '', self.nombre) if self.nombre else ''}. Esto es lo de hoy:"]
        filas = eventos_finca(self.db, desde=iso(self.hoy - timedelta(days=1)), hasta=iso(self.hoy), limite=500)
        cuenta: dict[str, int] = {}
        for f in filas:
            g = "PARTO" if str(f["tipo"]).upper() == "GEMELAR" else str(f["tipo"]).upper()
            if g in EVENTOS:
                cuenta[g] = cuenta.get(g, 0) + 1
        if cuenta:
            lineas.append("• Desde ayer se anotó: " + ", ".join(
                f"{n} {EVENTOS[g][1] if n == 1 else EVENTOS[g][2]}" for g, n in sorted(cuenta.items(), key=lambda x: -x[1])[:4]))
        c = datos_tareas(self.db, self.hoy)["conteos"]
        pendientes = [f"{c[k]} {uno if c[k] == 1 else varios}" for k, uno, varios in (
            ("partos", "parto próximo", "partos próximos"), ("palpar", "vaca para palpar", "vacas para palpar"),
            ("servir", "vaca para servir", "vacas para servir"), ("secar", "vaca para secar", "vacas para secar"),
            ("destetar", "cría para destetar", "crías para destetar")) if c.get(k)]
        lineas.append("• Pendiente: " + ", ".join(pendientes[:4]) if pendientes else "• No hay pendientes de reproducción ni destete.")
        return "\n".join(lineas) + "\n¿En qué le ayudo?"

    def _siguientes_preguntas(self) -> list[str]:
        """Dos o tres preguntas que siguen a la respuesta actual."""
        ctx = self.contexto
        if ctx.get("tema") == "saludo":
            return ["¿Qué tareas hay?", "¿Qué se registró esta semana?", "¿Cómo va la finca?"]
        c, tag = ctx.get("consulta"), ctx.get("tag")
        if isinstance(c, dict) and not c.get("tag") and c["evento"] in ("VENTA", "COMPRA", "MUERTE", "PARTO"):
            out = []
            if c["operacion"] in ("ultimo", "primero"):
                out += [f"¿Qué edad tiene la {tag}?"] if tag and c["evento"] == "PARTO" else []
                out.append(f"¿Cuántos {'partos' if c['evento'] == 'PARTO' else 'animales se vendieron' if c['evento'] == 'VENTA' else 'animales compramos' if c['evento'] == 'COMPRA' else 'animales murieron'} este año?")
            else:
                if c.get("desde") == f"{self.hoy.year}-01-01":
                    out.append("¿Y el año pasado?")
                out.append("¿Y la última?" if c["evento"] != "PARTO" else "¿Y el último?")
                if c["evento"] == "VENTA" and c["operacion"] != "dinero" and self.ver_precios:
                    out.append("¿Y cuánta plata fue?")
                if c["evento"] == "MUERTE":
                    out.append("¿De qué se mueren los animales?")
            return out[:3]
        if tag and re.search(r"\bpari|\bedad\b|\bvend|\bmurio\b", normalizar(str(ctx.get("texto") or ""))):
            return [f"¿En qué potrero está la {tag}?", f"Historial de la {tag}"]
        return []

    def _novedades(self, t: str) -> str:
        """Lo registrado en un periodo (7 días si no se dice), agrupado por tipo."""
        rango = self._rango_periodo(t) or (iso(self.hoy - timedelta(days=6)), iso(self.hoy), "en los últimos 7 días")
        filas = eventos_finca(self.db, desde=rango[0], hasta=min(rango[1], iso(self.hoy)), limite=500)
        if not filas:
            return f"📋 No hay nada registrado {rango[2]}."
        grupo_de = {tipo: g for g, tipos in GRUPOS_EVENTOS.items() for tipo in tipos}
        grupos: dict[str, list[dict]] = {}
        for f in filas:
            clave = str(f["tipo"] or "").upper()
            grupos.setdefault(grupo_de.get(clave, clave), []).append(f)
        tope = " (los 500 más recientes)" if len(filas) == 500 else ""
        lineas = [f"📋 <b>Registrado {rango[2]}: {len(filas)}</b>{tope}"]
        for g, fs in sorted(grupos.items(), key=lambda x: -len(x[1])):
            icono, singular, plural = EVENTOS[g][:3] if g in EVENTOS else ("•", g.lower().replace("_", " "), g.lower().replace("_", " "))
            tags = list(dict.fromkeys(str(f["tag"]) for f in fs))
            lineas.append(f"{icono} {len(fs)} {singular if len(fs) == 1 else plural}: "
                          f"{', '.join(tags[:8])}{'…' if len(tags) > 8 else ''}")
        return "\n".join(lineas)

    def _comparar_hato(self, t: str) -> str | None:
        """"La vaca más vieja", "el animal más pesado", "la que más ha parido"..."""
        if re.search(r"\bpotrero|\bmas\s+de\b|\bmenos\s+de\b", t):
            return None
        sql_sexo, quien = "", "Animales"
        if re.search(r"\bvacas?\b|\bhembras?\b", t):
            sql_sexo, quien = " AND UPPER(a.sexo) LIKE 'H%'", "Vacas"
        elif re.search(r"\btoros?\b|\bmachos?\b", t):
            sql_sexo, quien = " AND UPPER(a.sexo) LIKE 'M%'", "Machos"
        base = f"FROM animales a WHERE a.estado = 'ACTIVO'{sql_sexo}"
        sujeto = re.search(r"\bcual|\bque\b|\bquien|\bvacas?\b|\banimal|\btoros?\b|\bla\s+mas\b|\bel\s+mas\b", t)
        if not sujeto:
            return None
        if re.search(r"\bmas\s+(?:viej|antigu|edad)", t) or re.search(r"\bmas\s+(?:joven|nuev|pequen)", t):
            joven = bool(re.search(r"\bmas\s+(?:joven|nuev|pequen)", t))
            filas = self.db.query(
                f"SELECT a.tag, a.nombre, a.fecha_nacimiento v {base} AND a.fecha_nacimiento IS NOT NULL "
                f"AND a.fecha_nacimiento != '' AND a.fecha_nacimiento <= ? ORDER BY a.fecha_nacimiento {'DESC' if joven else 'ASC'} LIMIT 5",
                (iso(self.hoy),))
            return self._ranking("🎂", f"{quien} más {'jóvenes' if joven else 'viejos' if quien != 'Vacas' else 'viejas'}", filas,
                                 lambda v: f"{formatear_edad_zootecnica(to_date(v), self.hoy)} (nació el {str(v)[:10]})")
        if re.search(r"\bmas\s+(?:pesad|gord|grande)|\bpesan?\s+mas\b|\bmas\s+pesan?\b|\bmas\s+(?:livian|flac)|\bpesan?\s+menos\b", t):
            menos = bool(re.search(r"livian|flac|menos", t))
            filas = self.db.query(
                "SELECT a.tag, a.nombre, p.peso_kg v, p.fecha f FROM animales a JOIN pesajes p ON p.id = ("
                "SELECT x.id FROM pesajes x WHERE x.animal_id = a.id_animal AND x.peso_kg > 0 ORDER BY x.fecha DESC, x.id DESC LIMIT 1) "
                f"WHERE a.estado = 'ACTIVO'{sql_sexo} ORDER BY p.peso_kg {'ASC' if menos else 'DESC'} LIMIT 5")
            return self._ranking("⚖️", f"{quien} con {'menos' if menos else 'más'} peso (último pesaje)", filas,
                                 lambda v: f"{v:.0f} kg")
        if re.search(r"\bmas\s+(?:partos|crias|pari|ha\s+pari)|\bmas\s+veces\s+(?:ha\s+)?pari|\bpari\w*\s+mas\b|\bha\s+parido\s+mas\b", t):
            filas = self.db.query(
                "SELECT a.tag, a.nombre, COUNT(DISTINCT COALESCE(p.grupo_parto_id, p.id)) v FROM partos p "
                "JOIN animales a ON a.id_animal = p.vaca_id WHERE a.estado = 'ACTIVO' "
                "AND UPPER(COALESCE(p.tipo_evento, 'PARTO')) IN ('PARTO', 'GEMELAR') "
                "AND (p.id_cria IS NULL OR p.id_cria != p.vaca_id) GROUP BY a.id_animal ORDER BY v DESC, a.tag LIMIT 5")
            return self._ranking("🍼", "Vacas con más partos", filas, lambda v: f"{v} {'parto' if v == 1 else 'partos'}")
        if re.search(r"\bmas\s+(?:leche|litros|lechera|productora)|\bmejor(?:es)?\s+vacas?\b|\bmas\s+(?:produce|da)\b"
                     r"|\b(?:produce|da)n?\s+mas\b|\bmenos\s+leche\b|\b(?:produce|da)n?\s+menos\b", t):
            menos = "menos" in t
            filas = self.db.query(
                "SELECT a.tag, a.nombre, AVG(l.litros) v FROM produccion_leche l JOIN animales a ON a.id_animal = l.animal_id "
                "WHERE a.estado = 'ACTIVO' AND l.litros > 0 AND l.fecha >= ? AND l.fecha <= ? GROUP BY a.id_animal "
                f"ORDER BY v {'ASC' if menos else 'DESC'} LIMIT 5", (iso(self.hoy - timedelta(days=60)), iso(self.hoy)))
            if not filas:
                return "🥛 No hay leche registrada por vaca en los últimos 60 días para comparar."
            return self._ranking("🥛", f"Vacas con {'menos' if menos else 'más'} leche (promedio de 60 días)", filas,
                                 lambda v: f"{v:.1f} litros".replace(".", ","))
        return None

    @staticmethod
    def _ranking(icono: str, titulo: str, filas, fmt) -> str:
        if not filas:
            return f"{icono} No hay datos registrados para comparar."
        lineas = [f"{icono} <b>{titulo}:</b>"]
        for i, f in enumerate(filas, 1):
            nom = f" ({f['nombre']})" if f["nombre"] else ""
            fecha = f" · {f['f']}" if "f" in f.keys() and f["f"] else ""
            lineas.append(f"{i}. {'<b>' if i == 1 else ''}{f['tag']}{nom}{'</b>' if i == 1 else ''} — {fmt(f['v'])}{fecha}")
        return "\n".join(lineas) + "\n<i>Solo animales activos.</i>"

    def _peso_promedio(self, t: str) -> str:
        sexo = " AND UPPER(a.sexo) LIKE 'H%'" if _RE_HEMBRA.search(t) else " AND UPPER(a.sexo) LIKE 'M%'" if _RE_MACHO.search(t) else ""
        quien = "las hembras" if "'H%'" in sexo else "los machos" if sexo else "los animales"
        f = self.db.query_one(
            "SELECT AVG(p.peso_kg) v, COUNT(*) n FROM animales a JOIN pesajes p ON p.id = ("
            "SELECT x.id FROM pesajes x WHERE x.animal_id = a.id_animal AND x.peso_kg > 0 ORDER BY x.fecha DESC, x.id DESC LIMIT 1) "
            f"WHERE a.estado = 'ACTIVO'{sexo}")
        if not f or not f["n"]:
            return "⚖️ No hay pesajes registrados de animales activos."
        return f"⚖️ Peso promedio de {quien}: <b>{f['v']:.0f} kg</b> ({f['n']} con pesaje, según su último pesaje)."


_MASCULINOS = {"partos", "servicios", "tratamientos", "pesajes", "traslados", "destetes", "secados", "celos"}
