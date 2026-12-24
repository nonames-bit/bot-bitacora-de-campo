"""Agentes del resumen semanal: ciclo, permisos, revisor y respaldo por reglas."""
import json
import sqlite3
from datetime import date, timedelta

import pytest

from scripts.resumen_semanal_agentes import main
from src.agentes.resumen_semanal import AGENTES, Herramientas, coordinar, ejecutar_agente, formatear, revisar
from src.db.database import Database

HOY = date.today()
REPRO = AGENTES[0]


def _d(dias):
    return (HOY + timedelta(days=dias)).isoformat()


def _sembrar(db):
    db.registrar_animal("ATRAS", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-2000))
    db.registrar_diagnostico("ATRAS", fecha=_d(-120), resultado="PREÑADA", dias_gestacion=180)
    db.registrar_animal("VENDIDA", sexo="Hembra", estado="VENDIDO", fecha_nacimiento=_d(-2000))
    db.registrar_diagnostico("VENDIDA", fecha=_d(-120), resultado="PREÑADA", dias_gestacion=180)


def _guion(*respuestas):
    """Modelo falso que responde en orden."""
    cola = [r if isinstance(r, str) else json.dumps(r) for r in respuestas]
    return lambda sistema, conv: cola.pop(0)


def _fin(texto, *tags):
    return {"hallazgos": [{"texto": texto, "tags": list(tags), "prioridad": "alta"}]}


def test_ciclo_usa_herramientas_y_entrega(db):
    _sembrar(db)
    r = ejecutar_agente(REPRO, Herramientas(db, HOY), _guion(
        {"herramienta": "conteos"}, "```json\n" + json.dumps({"herramienta": "lista", "argumento": "partos"}) + "\n```",
        _fin("Revisar ya a ATRAS, tiene el parto atrasado", "ATRAS")))
    assert not r.por_reglas and r.hallazgos[0]["tags"] == ["ATRAS"]
    assert r.pasos[:2] == ["conteos()", "lista(partos)"]


def test_revisor_descarta_arete_y_numero_inventados():
    vistos = [{"total": 1, "animales": [{"tag": "V1", "dias": 12}]}]
    buenos, malos = revisar([
        {"texto": "V1 lleva 12 días", "tags": ["V1"], "prioridad": "alta"},
        {"texto": "Revisar", "tags": ["V99"], "prioridad": "alta"},
        {"texto": "V1 lleva 45 días", "tags": ["V1"], "prioridad": "alta"}], vistos)
    assert [b["texto"] for b in buenos] == ["V1 lleva 12 días"] and len(malos) == 2


def test_agente_no_usa_listas_de_otro(db):
    assert "error" in Herramientas(db, HOY).usar(REPRO, "lista", "tratamientos")
    assert "error" in Herramientas(db, HOY).usar(REPRO, "borrar", "ATRAS")


@pytest.mark.parametrize("respuestas", [
    ["no soy json"], [_fin("Inventado sin mirar")], [{"herramienta": "conteos"}] * 9,
    [{"herramienta": "conteos"}, _fin("Revisar", "V99")],
])
def test_si_el_modelo_falla_responde_por_reglas(db, respuestas):
    _sembrar(db)
    r = ejecutar_agente(REPRO, Herramientas(db, HOY), _guion(*respuestas))
    assert r.por_reglas and "ATRAS" in r.hallazgos[0]["tags"]


def test_coordinador_junta_los_tres_y_solo_activos(db):
    _sembrar(db)
    texto = formatear(coordinar(db, HOY))
    assert all(a.titulo in texto for a in AGENTES)
    assert "ATRAS" in texto and "VENDIDA" not in texto


def test_script_no_escribe(tmp_path, capsys, monkeypatch):
    ruta = tmp_path / "t.db"
    d = Database(str(ruta)).create_tables()
    _sembrar(d)
    d.close()
    antes = list(sqlite3.connect(ruta).iterdump())
    assert main(["--db", str(ruta), "--sin-ia", "--ver-pasos"]) == 0
    assert "ATRAS" in capsys.readouterr().out
    assert list(sqlite3.connect(ruta).iterdump()) == antes
    assert main(["--db", str(tmp_path / "no.db")]) == 1
