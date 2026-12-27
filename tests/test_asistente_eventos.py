"""Preguntas de eventos del chat (Jaime, 2026-12-26: "cuántos animales se
vendieron", "cuál fue la última parida"), memoria de la conversación y respaldo
con IA. La IA solo interpreta: los datos salen siempre de la base."""
from datetime import date

import pytest

from src.bot.bot_interface import Bot
from src.engine.query.eventos import validar_consulta
from src.engine.query_engine import QueryEngine
from src.llm import consultas

HOY = date(2026, 12, 26)
APROX = "Fecha aproximada: SG (Software Ganadero) marcó este animal como VENDIDO"


@pytest.fixture
def qe(db, tmp_path, monkeypatch):
    monkeypatch.setenv("CONSULTAS_SIN_ENTENDER_LOG", str(tmp_path / "log.txt"))
    for i in range(1, 9):
        db.registrar_animal(f"V00{i}", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=f"20{10 + i}-01-01")
    db.registrar_animal("T01", nombre="BRUNO", sexo="Macho", estado="ACTIVO", fecha_nacimiento="2018-01-01")
    db.registrar_animal("H01", sexo="Macho", estado="VENDIDO")  # vendido sin movimiento
    db.registrar_parto("V001", fecha="2026-12-20", sexo_cria="Macho")
    db.registrar_parto("V002", fecha="2026-12-02", sexo_cria="Hembra")
    db.registrar_parto("V003", fecha="2025-06-01", sexo_cria="Macho")
    db.registrar_parto("V004", fecha="2026-12-24", tipo_evento="ABORTO")
    db.registrar_movimiento("V006", fecha="2026-12-10", tipo_movimiento="VENTA", procedencia_destino="Don Luis", precio=2500000)
    db.registrar_movimiento("V007", fecha="2026-05-03", tipo_movimiento="VENTA", procedencia_destino="Subasta", precio=3000000)
    # Importada sin fecha real: no puede ser "la última venta".
    db.registrar_movimiento("V008", fecha="2026-12-25", tipo_movimiento="VENTA", notas=APROX)
    db.registrar_muerte("V005", fecha="2026-11-01", causa_presunta="rayo")
    db.registrar_servicio("V004", fecha="2026-12-22", tipo_servicio="IA", toro_pajilla="FIGO")
    db.registrar_pesaje("V004", fecha="2026-12-24", peso_kg=410)
    return QueryEngine(db, hoy=HOY)


@pytest.mark.parametrize("pregunta", [
    "cual fue la ultima parida", "¿Cuál fue la última vaca que parió?", "quien pario de ultimo", "ultimo parto",
    "cual fue el ultimo ternero nacido",
])
def test_ultima_parida(qe, pregunta):
    r = qe.responder(pregunta)
    assert "V001" in r and "2026-12-20" in r
    assert "V004" not in r  # un aborto no es un parto


@pytest.mark.parametrize("pregunta", ["ultima venta", "cual fue el ultimo animal vendido", "cuando fue la ultima venta"])
def test_ultima_venta_ignora_fechas_aproximadas(qe, pregunta):
    r = qe.responder(pregunta)
    assert "V006" in r and "Don Luis" in r and "V008" not in r


def test_total_vendidos_cuenta_los_que_no_tienen_fecha(qe):
    r = qe.responder("cuantos animales se vendieron")
    assert "<b>4</b>" in r and "1 sin fecha" in r


@pytest.mark.parametrize("pregunta,esperado", [
    ("cuanta plata entro por ventas en mayo", "$3.000.000"),
    ("a quien le vendimos la V006", "Don Luis"),
    ("quien compro la V006", "Don Luis"),
    ("de que se murio la V005", "rayo"),
    ("cual fue la ultima muerte", "V005"),
    ("cual fue la ultima vaca inseminada", "V004"),
    ("cuantas inseminaciones se hicieron este mes", "<b>1</b>"),
    ("cuantos nacimientos hubo en 2025", "V003"),
    ("partos en los ultimos 6 meses", "V002"),
    ("cual es la vaca mas vieja", "1. <b>V001</b>"),
    ("cual es el animal mas pesado", "V004"),
    ("que se registro esta semana", "1 servicio"),
    ("que edad tiene bruno", "8 años"),
    ("cuantos dias lleva parida la V001", "6 días"),
    ("animales vendidos en 2025", "No hay ventas"),
])
def test_preguntas_frecuentes(qe, pregunta, esperado):
    assert esperado in qe.responder(pregunta)
    assert qe.entendida


def test_ayer_no_es_el_mes(qe):
    assert "V001" not in qe.responder("cuantas vacas parieron ayer")


def _conversar(qe, *preguntas):
    ctx, r = None, ""
    for p in preguntas:
        r = qe.responder(p, anterior=ctx)
        ctx = qe.contexto
    return r


def test_memoria_de_la_conversacion(qe):
    assert "2025" in _conversar(qe, "cuantos animales se vendieron este año", "¿y el año pasado?")
    assert "V007" in _conversar(qe, "cuantos animales se vendieron", "y en mayo", "y la ultima?")
    assert "V002" in _conversar(qe, "cuando pario la V001", "¿y la V002?")
    assert "V007" in _conversar(qe, "a quien le vendimos la V006", "y la V007")
    assert "V001" in _conversar(qe, "que edad tiene bruno", "y la V001")
    assert "V001" in _conversar(qe, "cual fue la ultima parida", "que edad tiene?")
    # Una pregunta completa no arrastra la anterior.
    assert "Vacas (hembras" in _conversar(qe, "cuantos animales se vendieron este año", "cuantas vacas hay")


def test_trabajador_no_ve_precios(db, qe):
    q = QueryEngine(db, hoy=HOY, ver_precios=False)
    for p in ("ventas este año", "ultima venta", "a quien le vendimos la V006", "cuanta plata entro por ventas este año"):
        assert "$" not in q.responder(p)
    assert "$" not in Bot(db, hoy=HOY).procesar_texto("cual fue la ultima venta", rol="TRABAJADOR")


@pytest.mark.parametrize("texto", ["ultima venta", "ultimo parto", "ultimo tratamiento", "ultimo pesaje",
                                   "ultimo animal muerto", "ventas este año"])
def test_preguntar_por_voz_no_registra_nada(db, qe, texto):
    def conteo():
        return [db.query_one(f"SELECT COUNT(*) n FROM {t}")["n"]
                for t in ("animales", "partos", "movimientos", "muertes", "tratamientos", "pesajes", "revisiones")
                if db.query_one("SELECT 1 x FROM sqlite_master WHERE name = ?", (t,))]
    antes = conteo()
    r = Bot(db, hoy=HOY).procesar_texto(texto, rol="OWNER")
    assert conteo() == antes and "Registrad" not in r[:12]


def test_validar_consulta_descarta_basura():
    assert validar_consulta({"evento": "DROP TABLE"}, HOY) is None
    assert validar_consulta(["VENTA"], HOY) is None
    c = validar_consulta({"evento": "venta", "operacion": "borrar", "desde": "2026-13-99", "sexo": "x", "n": "abc",
                          "tag": "a'; DROP", "etiqueta": "<b>x"}, HOY)
    assert c == {"evento": "VENTA", "operacion": "resumen", "n": 1}


def _ia(monkeypatch, respuesta):
    vistos = []
    monkeypatch.setattr("src.agentes.resumen_semanal.modelo_configurado",
                        lambda **k: lambda s, conv: vistos.append((s, conv)) or respuesta)
    return vistos


RARA = "oiga mijo de los animalitos que ya no estan cual se fue mas recientico"


def test_ia_interpreta_y_la_base_responde(qe, monkeypatch):
    vistos = _ia(monkeypatch, '{"evento": "VENTA", "operacion": "ultimo"}')
    assert "V006" in qe.responder(RARA)
    enviado = str(vistos)
    assert RARA in enviado and "V006" not in enviado and "Don Luis" not in enviado  # no salen datos del hato
    _ia(monkeypatch, '{"pregunta": "cuando pario la V002"}')
    assert "2026-12-02" in qe.responder(RARA)


@pytest.mark.parametrize("respuesta", ['{"nada": true}', "no sé", None, '{"evento": "OTRO"}', '{"pregunta": "historial de la {arete}"}'])
def test_ia_que_no_sirve_cae_a_sugerencias(qe, monkeypatch, respuesta):
    _ia(monkeypatch, respuesta)
    assert "No entendí" in qe.responder(RARA) and not qe.entendida


def test_ia_apagada_o_sin_clave(qe, monkeypatch):
    assert consultas.interpretar_pregunta(RARA, HOY) is None  # sin clave
    vistos = _ia(monkeypatch, '{"evento": "VENTA"}')
    monkeypatch.setenv("CHAT_IA", "0")
    assert consultas.interpretar_pregunta(RARA, HOY) is None and not vistos


def test_preguntas_ofrecidas_a_la_ia_las_entienden_las_reglas(qe):
    for p in consultas.PREGUNTAS:
        texto = p.replace("{arete}", "V001").replace("{potrero}", "OLEGARIO")
        r = qe._responder_reglas(texto)
        assert r and "No entendí" not in r, p


def test_historial_por_periodo_en_consulta_sin_entender_da_ejemplos(qe):
    assert qe.responder("xyz blablabla raro nada que ver") and not qe.entendida
    assert len(qe.preguntas_sugeridas()) >= 3
    for p in qe.preguntas_sugeridas():
        qe.responder(p)
        assert qe.entendida, p


@pytest.fixture
def qa(db, qe):
    db.registrar_finanza(fecha="2026-12-05", tipo="EGRESO", categoria="INSUMOS", concepto="Sal", monto=300000)
    db.registrar_finanza(fecha="2026-11-05", tipo="EGRESO", categoria="INSUMOS", concepto="Droga", monto=120000)
    db.registrar_finanza(fecha="2026-12-15", tipo="INGRESO", categoria="LECHE", concepto="Quincena", monto=4000000, litros=2000)
    db.registrar_leche("V001", fecha="2026-12-10", litros=10)
    db.registrar_leche("V002", fecha="2026-12-10", litros=14)
    db.registrar_animal("C01", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2026-02-01")
    db.execute("UPDATE animales SET padre_id = (SELECT id_animal FROM animales WHERE tag = 'T01') WHERE tag = 'C01'")
    db.registrar_servicio("V003", fecha="2026-04-10", tipo_servicio="MONTA")
    db.registrar_diagnostico(vaca_tag="V003", fecha="2026-06-15", resultado="PREÑADA", dias_gestacion=66)
    return qe


@pytest.mark.parametrize("pregunta,esperado", [
    ("cuanto gastamos este mes", "$300.000"),
    ("cual fue el ultimo gasto", "Sal"),
    ("cuanto ganamos este mes", "Ganancia"),
    ("cuanto nos entro de leche este mes", "$2.000 el litro"),
    ("vendimos mas este año o el año pasado", "2026"),
    ("compara los partos de 2025 con 2026", "2025: <b>1</b>"),
    ("en que mes nacen mas terneros", "diciembre"),
    ("ventas por mes", "May 2026"),
    ("a quien le vendemos mas", "Don Luis"),
    ("de que se mueren los animales", "rayo: 1"),
    ("que toro tiene mas crias", "BRUNO"),
    ("cual fue la vaca mas cara que vendimos", "$3.000.000"),
    ("precio promedio de venta", "$2.750.000"),
    ("cuantos litros de leche este mes", "24 litros"),
    ("que vacas van a parir en enero", "2027-01-18"),
    ("cuantos abortos hubo este año", "V004"),
    ("que vacas llevan mas de un año sin parir", "V003"),
    ("que porcentaje de vacas esta preñada", "%"),
    ("cuantas vacas tienen mas de 10 años", "V001"),
    ("cuantos nacieron y cuantos murieron este año", "Muertes: <b>1</b>"),
    ("que vacas inseminaron con figo", "V004"),
    ("como va la finca", "Tareas pendientes"),
])
def test_analisis(qa, pregunta, esperado):
    assert esperado in qa.responder(pregunta)


def test_memoria_cambia_el_periodo_de_un_analisis(qa):
    assert "$120.000" in _conversar(qa, "¿cuánto gastamos este mes?", "¿y el mes pasado?")


def test_trabajador_no_ve_finanzas(db, qa):
    q = QueryEngine(db, hoy=HOY, ver_precios=False)
    for p in ("cuanto gastamos este mes", "cuanto ganamos este año", "a quien le vendemos mas", "precio promedio de venta",
              "ingresos de leche este mes", "vendimos mas este año o el año pasado", "como va la finca"):
        assert "$" not in q.responder(p), p


def test_ganancia_de_peso_no_es_plata(qa):
    assert "Finanzas" not in qa.responder("cual fue la ganancia de peso de la V004")


def test_saludo_con_lo_del_dia(db, qa):
    q = QueryEngine(db, hoy=HOY, nombre="Jaime Arcila")
    r = q.responder("hola")
    assert "Hola, Jaime." in r and "Pendiente" in r or "No hay pendientes" in r
    assert q.preguntas_sugeridas()


@pytest.mark.parametrize("pregunta", ["hola", "cual fue la ultima parida", "ultima venta", "cuantos animales se vendieron este año",
                                      "cuantos partos este año", "muertes este año", "que edad tiene la V001"])
def test_las_preguntas_sugeridas_se_entienden(qa, pregunta):
    qa.responder(pregunta)
    ctx, siguientes = qa.contexto, qa.preguntas_sugeridas()
    assert siguientes
    for s in siguientes:
        r = qa.responder(s, anterior=ctx)
        assert qa.entendida and "No encontré" not in r, s


# --- Avisos de datos faltantes (revisión con datos reales, 2026-12-27) ---

def test_sin_gastos_no_dice_ganancia(db, qe):
    db.registrar_finanza(fecha="2026-12-15", tipo="INGRESO", categoria="LECHE", concepto="Quincena", monto=4000000)
    r = qe.responder("cuanto ganamos este año")
    assert "Ganancia" not in r and "Entró" in r and "No hay gastos anotados" in r
    assert "1 venta no tiene precio" in r
    db.registrar_finanza(fecha="2026-12-05", tipo="EGRESO", categoria="INSUMOS", concepto="Sal", monto=300000)
    r = qe.responder("cuanto ganamos este año")
    assert "Ganancia" in r and "No hay gastos anotados" not in r


def test_nn_no_es_un_comprador(db, qe):
    db.registrar_movimiento("V003", fecha="2026-12-22", tipo_movimiento="VENTA", procedencia_destino="Nn", precio=1000000)
    r = qe.responder("a quien le vendemos mas")
    assert "Don Luis" in r and "Nn" not in r and "2 ventas no tienen el comprador" in r
    assert "a Nn" not in qe.responder("ultima venta")
    assert "Comprador: no se anotó" in qe.responder("a quien le vendimos la V003")


def test_avisa_si_faltan_palpaciones(db, qe):
    aviso = "no se les ha anotado palpación ni servicio"
    for i in range(10, 20):
        db.registrar_animal(f"V0{i}", sexo="Hembra", estado="ACTIVO", fecha_nacimiento="2019-01-01")
    for p in ("que vacas van a parir en enero", "cuantas vacas vacias hay", "como va la finca", "que porcentaje de vacas esta preñada"):
        assert aviso in qe.responder(p), p
    for i in range(10, 20):
        db.registrar_diagnostico(vaca_tag=f"V0{i}", fecha="2026-12-20", resultado="VACIA")
    assert aviso not in qe.responder("cuantas vacas vacias hay")


def test_avisa_si_la_leche_es_vieja(db, qe):
    db.registrar_leche("V001", fecha="2026-08-31", litros=10)
    assert "hace 117 días" in qe.responder("como va la finca")
    db.registrar_leche("V001", fecha="2026-12-25", litros=10)
    assert "último registro" not in qe.responder("como va la finca")
