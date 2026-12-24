"""Resumen de la semana: por reglas (lo normal), agentes con IA (opcional),
pantalla de la app y aviso de los lunes."""
import json
import sqlite3
from datetime import date, timedelta

import pytest

from scripts.resumen_semanal_agentes import main
from src.agentes.resumen_semanal import (AGENTES, Herramientas, armar_resumen, ejecutar_agente, formatear,
                                        revisar, texto_aviso)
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


def test_resumen_por_reglas_solo_activos(db):
    _sembrar(db)
    r = armar_resumen(db, HOY)
    assert not r["con_ia"]
    texto = formatear(r)
    assert "ATRAS" in texto and "VENDIDA" not in texto
    assert texto.index("🔴 Urgente") < texto.index("🟡 Para esta semana")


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


def _finca(db):
    """Un hato pequeño como el de la finca: un poco de todo."""
    _sembrar(db)  # ATRAS (parto atrasado) y VENDIDA (no cuenta)
    db.registrar_animal("PRONTO", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-2200))
    db.registrar_diagnostico("PRONTO", fecha=_d(-60), resultado="PREÑADA", dias_gestacion=220)  # pare en ~3 d
    db.registrar_animal("LEJOS", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-2200))
    db.registrar_diagnostico("LEJOS", fecha=_d(-10), resultado="PREÑADA", dias_gestacion=60)  # falta mucho
    db.registrar_animal("RET", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-2000))
    db.registrar_tratamiento("RET", fecha=_d(-2), producto="Oxitetraciclina", fecha_fin_retiro_leche=_d(4))
    db.registrar_animal("SERV", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-2000))
    db.registrar_servicio("SERV", fecha=_d(-50), tipo_servicio="IA", toro_pajilla="TORO1")
    db.registrar_animal("MUERTA", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-2000))
    db.registrar_parto("MUERTA", fecha=_d(-40), sexo_cria="Hembra", id_cria_tag="HUERF")
    db.registrar_muerte("MUERTA", fecha=_d(-3), causa_presunta="Rayo")


def _todos_los_tags(r):
    return {t for x in r["urgente"] + r["semana"] for t in x["tags"]}


def test_resumen_de_la_finca(db):
    _finca(db)
    r = armar_resumen(db, HOY)
    urg = " | ".join(x["texto"] for x in r["urgente"])
    sem = " | ".join(x["texto"] for x in r["semana"])
    assert "1 parto atrasado" in urg and "en retiro" in urg and "1 cría huérfana" in urg
    assert "1 parto esperado esta semana" in sem and "vaca para palpar" in sem
    tags = _todos_los_tags(r)
    assert {"ATRAS", "RET", "HUERF", "PRONTO", "SERV"} <= tags
    assert not tags & {"VENDIDA", "MUERTA"}
    assert not any("LEJOS" in x["tags"] for x in r["urgente"])  # su parto no es esta semana
    assert any("muerte" in x for x in r["registrado"])  # lo anotado esta semana
    assert "Sin partos atrasados" not in r["bien"]
    titulo, cuerpo = texto_aviso(r)
    assert titulo == "🐄 Resumen de la semana" and cuerpo.startswith("🔴 3 urgentes")
    assert "parto atrasado" in cuerpo


def test_hato_al_dia_va_bien(db):
    db.registrar_animal("SANA", sexo="Hembra", estado="ACTIVO", fecha_nacimiento=_d(-2000))
    r = armar_resumen(db, HOY)
    assert r["urgente"] == []
    assert {"Sin partos atrasados", "Ningún animal en retiro", "Sin crías huérfanas"} <= set(r["bien"])
    assert "Nada pendiente" in formatear(r)


def test_ia_solo_si_se_prende(monkeypatch):
    from src.agentes.resumen_semanal import ia_activada
    monkeypatch.delenv("RESUMEN_SEMANAL_IA", raising=False)
    assert not ia_activada()
    monkeypatch.setenv("RESUMEN_SEMANAL_IA", "1")
    assert ia_activada()


def test_con_ia_el_hallazgo_del_agente_reemplaza_su_parte(db):
    _sembrar(db)
    def modelo(sistema, conv):
        if "Reproducción" not in sistema:
            return "no json"  # los otros dos caen a reglas
        if len(conv) == 1:
            return json.dumps({"herramienta": "lista", "argumento": "partos"})
        return json.dumps(_fin("Revisar ya a ATRAS", "ATRAS"))
    r = armar_resumen(db, HOY, modelo)
    assert r["con_ia"] and r["urgente"][0]["texto"] == "Revisar ya a ATRAS"


def test_api_solo_owner_y_admin(tmp_path):
    from src.pwa.app import crear_app
    ruta = str(tmp_path / "api.db")
    users = tmp_path / "users.json"
    users.write_text(json.dumps([{"user_id": 1, "username": "o", "rol": "OWNER"},
                                 {"user_id": 2, "username": "t", "rol": "TRABAJADOR"}]), encoding="utf-8")
    base = Database(ruta).create_tables()
    _finca(base)
    base.close()
    client = crear_app(db_path=ruta, users_file=str(users)).test_client()
    with client.session_transaction() as s:
        s.update(autenticado=True, user_id=2, rol="TRABAJADOR")
    assert client.get("/api/resumen-semanal").status_code == 403
    with client.session_transaction() as s:
        s.update(autenticado=True, user_id=1, rol="OWNER")
    d = client.get("/api/resumen-semanal").get_json()
    assert d["urgente"] and "ATRAS" in d["urgente"][0]["tags"] and "pasos" not in d


def test_aviso_de_los_lunes_solo_dueno_y_admin(tmp_path, monkeypatch):
    from scripts import programador
    ruta = tmp_path / "p.db"
    base = Database(str(ruta)).create_tables()
    _sembrar(base)
    base.close()
    users = tmp_path / "u.json"
    users.write_text(json.dumps([{"user_id": 7, "rol": "OWNER"}, {"user_id": 8, "rol": "ADMIN"},
                                 {"user_id": 9, "rol": "MAYORDOMO"}, {"user_id": 10, "rol": "TRABAJADOR"}]))
    monkeypatch.setattr(programador, "DB", ruta)
    monkeypatch.setattr(programador, "USERS_FILE", users)
    monkeypatch.delenv("RESUMEN_SEMANAL_IA", raising=False)
    enviados = []
    import src.server.push_sender as ps
    monkeypatch.setattr(ps, "enviar_push", lambda db, titulo, cuerpo, **kw: enviados.append((titulo, cuerpo, kw)) or {})
    programador.push_resumen_semanal(HOY)
    (titulo, cuerpo, kw), = enviados
    assert titulo == "🐄 Resumen de la semana" and "ATRAS" not in titulo
    assert kw["url"] == "/?v=resumen" and sorted(kw["user_ids"], key=str) == sorted([None, 7, 8], key=str)
    lunes = [t for t in programador.TAREAS if t[0] == "push_resumen_semanal"][0]
    assert lunes[3](date(2026, 12, 21)) and not lunes[3](date(2026, 12, 22))
