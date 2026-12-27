"""Mixin de análisis para el chat: plata del libro, comparar dos periodos,
eventos por mes, a quién se vende más, qué toro deja más crías, leche de un
periodo, partos que vienen y resumen de la finca.

Va antes de las preguntas de un solo evento (eventos.py), porque reutiliza sus
palabras ("vendimos más este año o el pasado"). Lo del hato presente filtra
``estado = 'ACTIVO'``. Los valores en plata solo se muestran con
``ver_precios`` (OWNER/ADMIN), igual que la pantalla Finanzas."""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, timedelta

from ...db.database import SQL_POTRERO_REAL
from ...utils import iso, normalizar, to_date
from ..dashboard_data import SQL_VIENTRES_ACTIVOS
from ..tareas import _estado_actual
from .eventos import EVENTOS, nombre_real
from .helpers import MESES, NOMBRE_MES, RE_TIENE_PERIODO, _fmt_es_co

_GESTACION = 283
_SOLO_ADMIN = "🔒 Los valores en plata solo los ven el propietario y los administradores."
_RE_GASTO = re.compile(r"\bgast(?:o|os|amos|aron|e|ado)\b|\begresos?\b|\bpagamos\b")
_RE_GANANCIA = re.compile(r"\bganamos\b|\bganancias?\b|\butilidad(?:es)?\b|\bperdimos\s+plata\b|\brentab|\bingresos\b"
                          r"|\b(?:plata|dinero)\b.*\b(?:entro|entrado|ingreso|hay|hicimos)\b|\bcomo\s+(?:van|estan)\s+las\s+finanzas\b")
_RE_PERDIDA = re.compile(r"\babort(?:o|os|aron|ada|adas)\b|\bperdidas?\s+gestacional")


def _plata(v: float) -> str:
    n = int(round(v or 0))
    return f"-${_fmt_es_co(-n)}" if n < 0 else f"${_fmt_es_co(n)}"


def _barra(n: int, maximo: int) -> str:
    return "▇" * max(1, round(8 * n / maximo)) if n else ""


class AnalisisQueryMixin:
    """Requiere self.db, self.hoy, self.ver_precios y EventosQueryMixin."""

    def _responder_analisis(self, t: str, tag: str | None) -> str | None:
        t = re.sub(r"[?!.,;:¿¡]", "", t).strip()
        animal = self._animal_mencionado(t, tag)
        if re.search(r"\b(?:como\s+(?:va|esta|anda|vamos)|resumen|estado|informe)\b.*\bfinca\b|\bcomo\s+(?:va|esta)\s+(?:el\s+)?(?:hato|ganado)\b"
                     r"|\bresumen\s+(?:general|del\s+hato)\b", t):
            return self._resumen_finca()
        if not animal and re.search(r"\brecomiend|\bque\s+(?:tengo|hay|toca|debo)\s+(?:que\s+)?(?:hacer|revisar|atender)\b"
                                    r"|\b(?:vacas|animales)\s+(?:tengo|hay|debo)\s+(?:que\s+)?(?:revisar|atender)\b", t):
            return self._resumen_tareas()
        r = self._plata_del_libro(t)
        if r:
            return r
        if animal and any(c.isdigit() for c in str(tag or "")):
            return None
        for f in (self._comparar_periodos, self._por_mes, self._quien_mas, self._leche_periodo, self._partos_que_vienen,
                  self._reproduccion_general, self._datos_finca):
            r = f(t)
            if r:
                return r
        return self._varios_eventos(t)

    # ------------------------------------------------------------------ #
    # Plata
    # ------------------------------------------------------------------ #
    def _plata_del_libro(self, t: str) -> str | None:
        """Gastos, ingresos y ganancia del libro de Finanzas."""
        gasto, ganancia = _RE_GASTO.search(t), _RE_GANANCIA.search(t)
        leche = re.search(r"\bleche\b", t) and re.search(r"\bplata\b|\bpag|\bentr[oa]|\brecib|\bingres|\bpesos\b", t)
        if re.search(r"\bpeso\b|\bdiaria\b|\bgmd\b|\bkilos?\b", t):  # ganancia de peso
            return None
        if self._evento_en(t) in ("VENTA", "COMPRA") or not (gasto or ganancia or leche):
            return None
        if not self.ver_precios:
            return _SOLO_ADMIN
        rango = (self._rango_periodo(t) if re.search(RE_TIENE_PERIODO, t) else None) or (
            iso(date(self.hoy.year, 1, 1)), iso(self.hoy), f"este año ({self.hoy.year})")
        if gasto and re.search(r"\bultim[oa]s?\s+(?!\d+\s+(?:dias|mes|semana)|mes|semana|ano)", t):
            filas = self.db.query("SELECT fecha, categoria, concepto, contraparte, monto FROM finanzas "
                                  "WHERE UPPER(tipo) = 'EGRESO' AND fecha <= ? ORDER BY fecha DESC, id DESC LIMIT 5", (iso(self.hoy),))
            if not filas:
                return "💸 No hay gastos registrados."
            return "\n".join(["💸 <b>Últimos gastos:</b>"] + [
                f"• {f['fecha']} — {_plata(f['monto'])} · {f['concepto'] or self._categoria(f['categoria'])}"
                f"{' · ' + f['contraparte'] if f['contraparte'] else ''}" for f in filas])
        r = self.db.resumen_finanzas(rango[0], rango[1])
        cats = sorted(r["categorias"], key=lambda x: -x["total"])
        if leche and not gasto:
            fila = self.db.query_one(
                "SELECT SUM(monto) m, SUM(litros) l FROM finanzas WHERE UPPER(tipo) = 'INGRESO' "
                "AND UPPER(categoria) LIKE '%LECHE%' AND fecha >= ? AND fecha <= ?", rango[:2])
            if not fila or not fila["m"]:
                return f"🥛 No hay ingresos de leche registrados {rango[2]}."
            litros = f" por {_fmt_es_co(int(round(fila['l'])))} litros ({_plata(fila['m'] / fila['l'])} el litro)" if fila["l"] else ""
            return f"🥛 Ingresos por leche {rango[2]}: <b>{_plata(fila['m'])}</b>{litros}."
        if gasto and not ganancia:
            egresos = [c for c in cats if c["tipo"] == "EGRESO"]
            if not egresos:
                return f"💸 No hay gastos registrados {rango[2]}."
            lineas = [f"💸 Gastos {rango[2]}: <b>{_plata(r['total_egresos'])}</b>"]
            lineas += [f"• {self._categoria(c['categoria'])}: {_plata(c['total'])} "
                       f"({100 * c['total'] / (r['total_egresos'] or 1):.0f}%)" for c in egresos[:8]]
            return "\n".join(lineas)
        if not cats:
            return f"💵 No hay ingresos ni gastos registrados {rango[2]}."
        sin_precio = sum(1 for f in self._filas_evento({"evento": "VENTA", "desde": rango[0], "hasta": rango[1]}) if not f["precio"])
        falta_precio = (f"\n⚠️ {sin_precio} {'venta no tiene' if sin_precio == 1 else 'ventas no tienen'} precio anotado: "
                        "pudo entrar más plata.") if sin_precio else ""
        if not r["total_egresos"]:
            # Sin gastos anotados lo que entró no es ganancia.
            lineas = [f"💵 Entró {rango[2]}: <b>{_plata(r['total_ingresos'])}</b>"]
            lineas += [f"• {self._categoria(c['categoria'])}: {_plata(c['total'])}" for c in cats if c["tipo"] == "INGRESO"][:5]
            return "\n".join(lineas) + ("\n⚠️ No hay gastos anotados en ese periodo, así que no puedo decir la ganancia: "
                                        "esto es solo lo que entró.") + falta_precio
        palabra = "Ganancia" if r["utilidad"] >= 0 else "Pérdida"
        lineas = [f"💵 <b>Finanzas {rango[2]}</b>",
                  f"Entró: <b>{_plata(r['total_ingresos'])}</b> · Salió: <b>{_plata(r['total_egresos'])}</b>",
                  f"{palabra}: <b>{_plata(abs(r['utilidad']))}</b>"]
        lineas += [f"• {self._categoria(c['categoria'])}: {_plata(c['total'])}" for c in cats if c["tipo"] == "INGRESO"][:5]
        return "\n".join(lineas) + "\n<i>Según lo anotado en Finanzas y las ventas y compras con precio.</i>" + falta_precio

    @staticmethod
    def _categoria(c) -> str:
        return str(c or "Sin categoría").replace("_", " ").capitalize()

    # ------------------------------------------------------------------ #
    # Comparaciones
    # ------------------------------------------------------------------ #
    def _dos_periodos(self, t: str) -> list[tuple[str, str, str]]:
        """Los periodos que menciona la pregunta, hasta dos. "Este año contra el
        pasado" compara lo mismo del año: del 1 de enero hasta el mismo día."""
        if re.search(r"\banos?\b", t) and re.search(r"\beste\b", t) and re.search(r"\bpasado\b|\banterior\b", t) \
                and not re.search(r"\bmes\b", t):
            h = self.hoy
            fin = date(h.year - 1, h.month, min(h.day, 28) if h.month == 2 else h.day)
            return [(iso(date(h.year, 1, 1)), iso(h), f"{h.year}"),
                    (iso(date(h.year - 1, 1, 1)), iso(fin), f"{h.year - 1}")]
        if re.search(r"\beste\s+mes\b", t) and re.search(r"\bpasado\b|\banterior\b", t):
            previo = self.hoy.replace(day=1) - timedelta(days=1)
            return [(iso(self.hoy.replace(day=1)), iso(self.hoy), "este mes"),
                    (iso(previo.replace(day=1)), iso(previo), "el mes pasado (completo)")]
        anios = list(dict.fromkeys(re.findall(r"\b20\d\d\b", t)))
        meses = list(dict.fromkeys(m for m in re.findall(r"[a-z]+", t) if m in MESES))
        if len(meses) == 2:
            return [r for m in meses if (r := self._rango_periodo(m + (f" {anios[0]}" if len(anios) == 1 else "")))]
        if len(anios) == 2:
            return [(f"{a}-01-01", f"{a}-12-31", a) for a in anios]
        return []

    def _comparar_periodos(self, t: str) -> str | None:
        evento = self._evento_en(t)
        if not evento or not re.search(r"\bmas\b|\bmenos\b|\bcompar|\bvs\b|\bcontra\b|\bversus\b|\bo\b|\by\b|\bcon\b|\bdiferencia\b", t):
            return None
        periodos = self._dos_periodos(t)
        if len(periodos) != 2:
            return None
        icono, _s, plural = EVENTOS[evento][:3]
        lineas, cuentas, aprox = [f"{icono} <b>{plural.capitalize()}: comparación</b>"], [], 0
        for desde, hasta, etiqueta in periodos:
            filas = self._filas_evento({"evento": evento, "desde": desde, "hasta": hasta})
            aprox += sum(1 for f in filas if f["aprox"])
            cuentas.append(len(filas))
            total = sum(f["precio"] or 0 for f in filas)
            plata = f" · {_plata(total)}" if total and self.ver_precios else ""
            lineas.append(f"• {etiqueta[:1].upper() + etiqueta[1:]}: <b>{len(filas)}</b>{plata}")
        dif = cuentas[0] - cuentas[1]
        lineas.append("Van iguales." if not dif else f"{abs(dif)} {'más' if dif > 0 else 'menos'} en {periodos[0][2]} que en {periodos[1][2]}."
                      .replace("en este", "este").replace("en el ", "el "))
        if periodos[0][2] == str(self.hoy.year) and periodos[1][1][:4] == str(self.hoy.year - 1) and periodos[1][1][5:] != "12-31":
            lineas.append(f"<i>Los dos años hasta el {self.hoy.day} de {NOMBRE_MES[self.hoy.month]}.</i>")
        if aprox:
            lineas.append(f"<i>{aprox} con fecha aproximada (importación de Software Ganadero).</i>")
        return "\n".join(lineas)

    def _por_mes(self, t: str) -> str | None:
        evento = self._evento_en(t) or ("PARTO" if re.search(r"\bnacen\b|\bparen\b", t) else None)
        cual_mes = re.search(r"\b(?:que|cual)\s+mes(?:es)?\b|\bmes(?:es)?\s+(?:con|que)\s+mas\b", t)
        if not evento or not (cual_mes or re.search(r"\b(?:por|cada)\s+mes\b|\bmensual", t)):
            return None
        icono, _s, plural = EVENTOS[evento][:3]
        if cual_mes:
            filas = [f for f in self._filas_evento({"evento": evento}) if not f["aprox"]]
            cuenta = Counter(int(f["fecha"][5:7]) for f in filas)
            if not cuenta:
                return f"{icono} No hay {plural} con fecha registrada."
            tope = max(cuenta.values())
            lineas = [f"{icono} <b>{plural.capitalize()} por mes del año (todo el historial):</b>"]
            lineas += [f"{NOMBRE_MES[m][:3].capitalize()} {_barra(cuenta[m], tope)} {cuenta[m]}" for m in range(1, 13)]
            mejores = [NOMBRE_MES[m] for m, n in cuenta.items() if n == tope]
            return "\n".join(lineas) + f"\nEl mes con más: <b>{' y '.join(sorted(mejores, key=lambda x: MESES[x]))}</b>."
        rango = self._rango_periodo(t) if re.search(RE_TIENE_PERIODO, t) else None
        if not rango:
            inicio = date(self.hoy.year - 1, self.hoy.month, 1)
            inicio = date(inicio.year + (inicio.month == 12), inicio.month % 12 + 1, 1)
            rango = (iso(inicio), iso(self.hoy), "en los últimos 12 meses")
        filas = [f for f in self._filas_evento({"evento": evento, "desde": rango[0], "hasta": rango[1]}) if not f["aprox"]]
        if not filas:
            return f"{icono} No hay {plural} con fecha registrada {rango[2]}."
        cuenta = Counter(f["fecha"][:7] for f in filas)
        tope = max(cuenta.values())
        d, fin, meses = date.fromisoformat(max(rango[0], min(cuenta) + "-01")).replace(day=1), min(rango[1], iso(self.hoy)), []
        while iso(d) <= fin and len(meses) < 24:
            meses.append(iso(d)[:7])
            d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        return "\n".join([f"{icono} <b>{plural.capitalize()} por mes {rango[2]}: {len(filas)}</b>"] + [
            f"{NOMBRE_MES[int(m[5:])][:3].capitalize()} {m[:4]} {_barra(cuenta[m], tope)} {cuenta[m]}" for m in meses])

    def _quien_mas(self, t: str) -> str | None:
        """Mejor comprador, causas de muerte, toros con más crías, venta más
        cara, precio promedio y vacas servidas con un toro."""
        rango = self._rango_periodo(t) if re.search(RE_TIENE_PERIODO, t) else None
        c = {"desde": rango[0], "hasta": rango[1]} if rango else {}
        per = f" {rango[2]}" if rango else ""
        venta = re.search(EVENTOS["VENTA"][4] + r"|\bvend(?:emos|en)\b|\bcomprador", t)
        if venta and (re.search(r"\bquien(?:es)?\b.*\bmas\b|\b(?:mejor|principal)(?:es)?\s+comprador|\bcompradores\b", t)):
            todas = self._filas_evento({"evento": "VENTA", **c})
            filas = [f for f in todas if nombre_real(f["detalle"])]
            if not filas:
                return f"💰 No hay ventas con el comprador anotado{per}."
            sin = len(todas) - len(filas)
            nombres: dict[str, str] = {}
            cuenta: Counter = Counter()
            plata: Counter = Counter()
            for f in filas:
                k = normalizar(f["detalle"])
                nombres.setdefault(k, str(f["detalle"]).strip())
                cuenta[k] += 1
                plata[k] += f["precio"] or 0
            return "\n".join([f"💰 <b>A quién se le ha vendido más{per}:</b>"] + [
                f"{i}. {nombres[k]} — {n} {'animal' if n == 1 else 'animales'}"
                f"{' · ' + _plata(plata[k]) if plata[k] and self.ver_precios else ''}" for i, (k, n) in enumerate(cuenta.most_common(5), 1)]
                + ([f"⚠️ {sin} {'venta no tiene' if sin == 1 else 'ventas no tienen'} el comprador anotado."] if sin else []))
        if re.search(r"\b(?:de\s+que|por\s+que)\s+se\s+(?:mueren|murieron|han\s+muerto|estan\s+muriendo)\b|\bcausas?\s+(?:de\s+)?(?:la\s+|las\s+)?muert", t):
            filas = self._filas_evento({"evento": "MUERTE", **c})
            if not filas:
                return f"⚰️ No hay muertes registradas{per}."
            cuenta = Counter(str(f["detalle"] or "sin causa anotada").strip().lower() for f in filas)
            return "\n".join([f"⚰️ <b>Causas de muerte{per} ({len(filas)}):</b>"] + [f"• {k}: {n}" for k, n in cuenta.most_common(8)])
        if re.search(r"\btoros?\b|\bpajillas?\b|\bpadres?\b", t) and re.search(r"\bmas\b", t) \
                and re.search(r"\bcrias\b|\bhij[oa]s\b|\bprena|\bterneros\b|\bdejado\b", t):
            filas = self.db.query(
                "SELECT p.tag, p.nombre, COUNT(*) v, SUM(a.estado = 'ACTIVO') act FROM animales a "
                "JOIN animales p ON p.id_animal = a.padre_id WHERE a.id_animal != p.id_animal "
                "GROUP BY p.id_animal ORDER BY v DESC, p.tag LIMIT 5")
            if not filas:
                return "🐂 Ninguna cría tiene el padre registrado todavía."
            return "\n".join(["🐂 <b>Toros con más crías registradas:</b>"] + [
                f"{i}. {f['tag']}{' (' + f['nombre'] + ')' if f['nombre'] else ''} — {f['v']} "
                f"({f['act'] or 0} en la finca)" for i, f in enumerate(filas, 1)]) + "\n<i>Solo cuentan crías con padre anotado.</i>"
        if venta and re.search(r"\bmas\s+(?:car|barat)|\bmejor\s+(?:precio|venta)|\bpromedio\b|\ba\s+como\b", t):
            if not self.ver_precios:
                return _SOLO_ADMIN
            base = {"evento": "VENTA", **c, **{k: v for k, v in self._filtros_en(t, "VENTA").items() if k in ("sexo", "crias")}}
            filas = sorted((f for f in self._filas_evento(base) if f["precio"]), key=lambda f: -f["precio"])
            if not filas:
                return f"💰 No hay ventas con precio anotado{per}."
            filtro = self._filtro_texto(base)
            if re.search(r"\bpromedio\b|\ba\s+como\b", t):
                return (f"💰 Precio promedio de venta{filtro}{per}: <b>{_plata(sum(f['precio'] for f in filas) / len(filas))}</b> "
                        f"({len(filas)} con precio)\nMás alto: {_plata(filas[0]['precio'])} ({filas[0]['tag']}) · "
                        f"más bajo: {_plata(filas[-1]['precio'])} ({filas[-1]['tag']})")
            barata = "barat" in t
            return "\n".join([f"💰 <b>Ventas{filtro} más {'baratas' if barata else 'caras'}{per}:</b>"] + [
                self._linea_evento("VENTA", f) for f in (filas[::-1] if barata else filas)[:5]])
        m = re.search(r"\b(?:insemina\w+|servid\w+|servi\w+|montad\w+|prenad\w+)\s+(?:con|por|de)\s+(?:el\s+toro\s+|la\s+pajilla\s+|el\s+|toro\s+)?([a-z0-9][a-z0-9 \-]{2,25})$", t)
        if m:
            buscado = m.group(1).strip()
            filas = [f for f in self._filas_evento({"evento": "SERVICIO"}) if buscado in normalizar(f["detalle"] or "")]
            if not filas:
                return f"🐂 No hay servicios registrados con '{buscado}'."
            return "\n".join([f"🐂 <b>Servicios con {buscado.upper()}: {len(filas)}</b>"] + [self._linea_evento("SERVICIO", f) for f in filas[:15]]
                             + ([f"<i>... y {len(filas) - 15} más.</i>"] if len(filas) > 15 else []))
        return None

    # ------------------------------------------------------------------ #
    # Leche, reproducción y datos de la finca
    # ------------------------------------------------------------------ #
    def _leche_periodo(self, t: str) -> str | None:
        if not re.search(r"\bleche\b|\blitros\b", t):
            return None
        por_vaca = re.search(r"\bpromedio\b|\bpor\s+vaca\b", t)
        rango = self._rango_periodo(t) if re.search(RE_TIENE_PERIODO, t) else None
        if not (rango or por_vaca) or re.search(r"\bretiro\b|\bhoy\b|\bayer\b|\bcontrol\b", t):
            return None
        rango = rango or (iso(self.hoy - timedelta(days=29)), iso(self.hoy), "en los últimos 30 días")
        f = self.db.query_one("SELECT SUM(litros) l, COUNT(DISTINCT fecha) d, COUNT(DISTINCT animal_id) v, COUNT(*) n "
                              "FROM produccion_leche WHERE litros > 0 AND fecha >= ? AND fecha <= ?", rango[:2])
        if not f or not f["l"]:
            return f"🥛 No hay leche registrada {rango[2]}."
        return (f"🥛 Leche {rango[2]}: <b>{_fmt_es_co(int(round(f['l'])))} litros</b> en {f['d']} días con registro.\n"
                f"Promedio: {_fmt_es_co(int(round(f['l'] / f['d'])))} litros por día · "
                f"{f['l'] / f['n']:.1f} litros por vaca al día ({f['v']} vacas).".replace(".0 litros por vaca", " litros por vaca"))

    def _rango_futuro(self, t: str) -> tuple[date, date, str] | None:
        h = self.hoy
        m = re.search(r"\bproxim[oa]s?\s+(\d+)\s+(dias|semanas|meses)\b", t)
        if m:
            n = min(int(m.group(1)), 300) * {"dias": 1, "semanas": 7, "meses": 30}[m.group(2)]
            return h, h + timedelta(days=min(n, 400)), f"en los próximos {m.group(1)} {m.group(2)}"
        def mes(anio, mm, nombre):
            sig = date(anio + (mm == 12), mm % 12 + 1, 1)
            return max(h, date(anio, mm, 1)), sig - timedelta(days=1), nombre
        if re.search(r"\b(?:proximo\s+mes|mes\s+(?:que\s+viene|entrante|proximo))\b", t):
            return mes(h.year + (h.month == 12), h.month % 12 + 1, "el próximo mes")
        if re.search(r"\besta\s+semana\b", t):
            return h, h + timedelta(days=7), "en los próximos 7 días"
        if re.search(r"\beste\s+mes\b", t):
            return mes(h.year, h.month, "lo que queda de este mes")
        m = next((x for x in re.findall(r"[a-z]+", t) if x in MESES), None)
        if m:
            anio = h.year + (MESES[m] < h.month)
            return mes(anio, MESES[m], f"en {NOMBRE_MES[MESES[m]]} de {anio}")
        return None

    def _partos_que_vienen(self, t: str) -> str | None:
        """Vacas que paren en un mes o plazo futuro. Con diagnóstico, por los
        días de gestación; servidas sin palpar, por la fecha del servicio."""
        if not re.search(r"\bparir\b|\bparen\b|\bpariran\b|\bpartos?\s+(?:esperad|programad|que\s+vienen|proxim)|\bproxim[oa]s?\s+partos?\b", t) \
                or re.search(r"\bdeb[ií]an?\b|\batrasad|\bsin\s+parir\b", t):
            return None
        rango = self._rango_futuro(t)
        if not rango:
            if not re.search(r"\bproxim|\bva\b|\bvan\b|\bfaltan?\b|\bpuede", t):
                return None
            rango = (self.hoy, self.hoy + timedelta(days=30), "en los próximos 30 días")
        lista = []
        for r in self.db.query(SQL_VIENTRES_ACTIVOS):
            estado = _estado_actual(r)
            if estado not in ("PRENADA", "EN_ESPERA"):
                continue
            fep = to_date(r["ult_serv_fep"]) or (to_date(r["ult_serv_fecha"]) + timedelta(days=_GESTACION) if to_date(r["ult_serv_fecha"]) else None)
            if estado == "PRENADA" and r["ult_diag_dias"] and to_date(r["ult_diag_fecha"]):
                fep = to_date(r["ult_diag_fecha"]) + timedelta(days=_GESTACION - int(r["ult_diag_dias"]))
            if fep and rango[0] <= fep <= rango[1]:
                lista.append((fep, r["tag"], r["nombre"], estado))
        aviso = self._aviso_reproduccion()
        if not lista:
            return f"🍼 No hay partos esperados {rango[2]}, según los servicios y palpaciones registrados.{aviso}"
        lista.sort(key=lambda x: (x[0], x[1]))
        lineas = [f"🍼 Partos esperados {rango[2]}: <b>{len(lista)}</b>"]
        lineas += [f"• {iso(f)} — {tag}{f' ({nom})' if nom else ''}{' · sin confirmar preñez' if e == 'EN_ESPERA' else ''}" for f, tag, nom, e in lista[:20]]
        if len(lista) > 20:
            lineas.append(f"<i>... y {len(lista) - 20} más.</i>")
        return "\n".join(lineas) + aviso

    def _reproduccion_general(self, t: str) -> str | None:
        if re.search(r"\bporcentaje\b|\btasa\s+de\s+pre", t) and re.search(r"\bpre[nñ]", t):
            g = self._vientres_por_estado()
            total = sum(len(v) for v in g.values())
            if not total:
                return "🐄 No hay hembras adultas activas registradas."
            return (f"🐄 <b>{100 * len(g['PRENADA']) / total:.0f}%</b> preñadas: {len(g['PRENADA'])} de {total} vacas y novillas activas.\n"
                    f"{len(g['VACIA'])} vacías · {len(g['EN_ESPERA'])} servidas sin diagnóstico.{self._aviso_reproduccion()}")
        if _RE_PERDIDA.search(t):
            rango = self._rango_periodo(t) if re.search(RE_TIENE_PERIODO, t) else None
            filas = self.db.query(
                "SELECT p.fecha, a.tag, a.nombre, p.tipo_evento FROM partos p JOIN animales a ON a.id_animal = p.vaca_id "
                "WHERE UPPER(p.tipo_evento) NOT IN ('PARTO', 'GEMELAR') AND p.fecha >= ? AND p.fecha <= ? ORDER BY p.fecha DESC, p.id DESC",
                rango[:2] if rango else ("0001-01-01", iso(self.hoy)))
            per = f" {rango[2]}" if rango else " en total"
            if not filas:
                return f"⚠️ No hay abortos ni pérdidas registradas{per}."
            return "\n".join([f"⚠️ Abortos y pérdidas{per}: <b>{len(filas)}</b>"] + [
                f"• {f['fecha']} — {f['tag']}{' (' + f['nombre'] + ')' if f['nombre'] else ''} · "
                f"{str(f['tipo_evento']).replace('_', ' ').lower()}" for f in filas[:15]])
        m = re.search(r"\bmas\s+de\s+(?:(\d+)|un[oa]?)\s+(anos?|meses|mes|dias)\s+sin\s+parir\b", t)
        no_paridas = re.search(r"\bno\s+(?:han\s+parido|parieron|ha\s+parido)\b", t)
        if m or no_paridas:
            if m:
                n = int(m.group(1) or 1)
                dias = min(n * {"a": 365, "m": 30, "d": 1}[m.group(2)[0]], 20000)
                corte, texto = self.hoy - timedelta(days=dias), f"hace más de {n} {'año' if n == 1 and m.group(2)[0] == 'a' else m.group(2).replace('anos', 'años')}"
            else:
                rango = self._rango_periodo(t) if re.search(RE_TIENE_PERIODO, t) else None
                corte = to_date(rango[0]) if rango else self.hoy - timedelta(days=365)
                texto = f"sin parto {rango[2]}" if rango else "hace más de 1 año"
            filas = sorted((to_date(r["ult_parto"]), r["tag"], r["nombre"], _estado_actual(r)) for r in self.db.query(SQL_VIENTRES_ACTIVOS)
                           if r["n_partos"] and to_date(r["ult_parto"]) and to_date(r["ult_parto"]) < corte)
            if not filas:
                return f"✅ Ninguna vaca activa con último parto {texto}." if m else f"✅ Ninguna vaca activa {texto}."
            est = {"PRENADA": "preñada", "EN_ESPERA": "servida sin palpar"}
            lineas = [f"🐄 Vacas {'con último parto ' if texto.startswith('hace') else ''}{texto}: <b>{len(filas)}</b>"]
            lineas += [f"• {tag}{f' ({nom})' if nom else ''} — parió el {iso(f)} · {est.get(e, 'vacía')}" for f, tag, nom, e in filas[:20]]
            if len(filas) > 20:
                lineas.append(f"<i>... y {len(filas) - 20} más.</i>")
            return "\n".join(lineas) + "\n<i>Solo vacas activas que ya han parido alguna vez.</i>"
        return None

    def _datos_finca(self, t: str) -> str | None:
        """Potreros, hectáreas, razas y edades del hato."""
        if re.search(r"\bcuant[oa]s\s+potreros\b|\bhectareas\b|\bpotrero\s+(?:es\s+el\s+)?mas\s+(?:grande|pequeno)\b|\btamano\b.*\bfinca\b", t) \
                and not re.search(r"\blist|\bocupad|\bvacios?\b|\bdescans", t):
            filas = self.db.query(f"SELECT nombre, area_has FROM potreros WHERE {SQL_POTRERO_REAL} ORDER BY area_has DESC, nombre")
            if not filas:
                return "🌿 No hay potreros registrados en el mapa."
            con = [f for f in filas if f["area_has"]]
            def ha(v):
                return f"{v:.1f}".replace(".", ",") + " ha"
            if not con:
                return f"🌿 Hay <b>{len(filas)}</b> potreros en el mapa, sin área registrada."
            return (f"🌿 Hay <b>{len(filas)}</b> potreros en el mapa, con <b>{ha(sum(f['area_has'] for f in con))}</b> en total.\n"
                    f"El más grande: {con[0]['nombre']} ({ha(con[0]['area_has'])}) · el más pequeño: {con[-1]['nombre']} ({ha(con[-1]['area_has'])}).")
        if re.search(r"\b(?:por|que|cuales)\s+(?:son\s+las\s+)?razas?\b", t):
            filas = self.db.query("SELECT COALESCE(NULLIF(TRIM(raza), ''), 'Sin raza') r, COUNT(*) n FROM animales "
                                  "WHERE estado = 'ACTIVO' GROUP BY UPPER(r) ORDER BY n DESC")
            total = sum(f["n"] for f in filas) or 1
            lineas = [f"🧬 <b>Animales activos por raza ({_fmt_es_co(sum(f['n'] for f in filas))}):</b>"]
            lineas += [f"• {f['r']}: {f['n']} ({100 * f['n'] / total:.0f}%)" for f in filas[:12]]
            if len(filas) > 12:
                lineas.append(f"<i>... y {len(filas) - 12} razas o cruces más.</i>")
            return "\n".join(lineas)
        m = re.search(r"\b(mas|menos|mayores|menores)\s+de\s+(\d{1,2})\s+anos\b", t)
        if m and re.search(r"\bvacas?\b|\banimal|\btoros?\b|\bhembras?\b|\bmachos?\b", t):
            mayor, n = m.group(1).startswith(("mas", "may")), int(m.group(2))
            sexo = "H" if re.search(r"\bvacas?\b|\bhembras?\b", t) else "M" if re.search(r"\btoros?\b|\bmachos?\b", t) else ""
            corte = iso(date(self.hoy.year - n, self.hoy.month, min(self.hoy.day, 28)))
            filas = self.db.query(
                "SELECT tag, fecha_nacimiento FROM animales WHERE estado = 'ACTIVO' AND fecha_nacimiento IS NOT NULL "
                f"AND fecha_nacimiento != '' AND fecha_nacimiento {'<' if mayor else '>'} ? AND UPPER(COALESCE(sexo, '')) LIKE ? "
                "ORDER BY fecha_nacimiento", (corte, sexo + "%"))
            quien = {"H": "Hembras activas", "M": "Machos activos"}.get(sexo, "Animales activos")
            lineas = [f"🎂 {quien} de {'más' if mayor else 'menos'} de {n} años: <b>{len(filas)}</b>"]
            if filas:
                lineas.append(", ".join(f["tag"] for f in filas[:30]) + (f" y {len(filas) - 30} más" if len(filas) > 30 else ""))
            return "\n".join(lineas)
        return None

    def _resumen_finca(self) -> str:
        """Cómo va la finca: hato, reproducción, leche, lo de la semana y lo pendiente."""
        cats, g = self._categorias_hato(), self._vientres_por_estado()
        total = len(cats["hembras"]) + len(cats["machos"])
        lineas = ["🐄 <b>Cómo va la finca</b>",
                  f"• Hato: <b>{_fmt_es_co(total)}</b> activos ({len(cats['vacas_ordeno'])} vacas en ordeño, {len(cats['vacas_secas'])} secas, "
                  f"{len(cats['terneros']) + len(cats['terneras'])} crías)",
                  f"• Reproducción: {len(g['PRENADA'])} preñadas, {len(g['VACIA'])} vacías, {len(g['EN_ESPERA'])} por palpar"]
        leche = self._leche_hato()
        if leche.startswith("🥛"):
            lineas.append("• " + leche.split("\n")[0].replace("🥛 ", ""))
        desde, contados = iso(self.hoy - timedelta(days=29)), []
        for e in ("PARTO", "VENTA", "MUERTE"):
            n = sum(1 for f in self._filas_evento({"evento": e, "desde": desde}) if not f["aprox"])
            contados.append(f"{n} {EVENTOS[e][1] if n == 1 else EVENTOS[e][2]}")
        lineas.append("• Últimos 30 días: " + ", ".join(contados))
        return "\n".join(lineas) + self._aviso_reproduccion() + "\n\n" + self._resumen_tareas()

    def _varios_eventos(self, t: str) -> str | None:
        """"Cuántos nacieron y cuántos murieron este año": una respuesta por evento."""
        if " y " not in t or not re.search(r"\bcuant", t) or not re.search(RE_TIENE_PERIODO, t):
            return None
        presentes = [e for e in ("PARTO", "MUERTE", "VENTA", "COMPRA", "DESTETE") if re.search(EVENTOS[e][4], t)]
        rango = self._rango_periodo(t)
        if len(presentes) < 2 or not rango:
            return None
        nombres = {"PARTO": "Nacimientos (partos)", "MUERTE": "Muertes", "VENTA": "Ventas", "COMPRA": "Compras", "DESTETE": "Destetes"}
        return "\n".join([f"📋 <b>{rango[2][:1].upper() + rango[2][1:]}:</b>"] + [
            f"{EVENTOS[e][0]} {nombres[e]}: <b>{len(self._filas_evento({'evento': e, 'desde': rango[0], 'hasta': rango[1]}))}</b>" for e in presentes])
