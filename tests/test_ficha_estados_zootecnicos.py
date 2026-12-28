# -*- coding: utf-8 -*-
"""Pruebas unitarias para estados fisiológicos y reproductivos zootécnicos."""
import sys, os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from datetime import date, timedelta

from src.engine.dashboard_data import calcular_estados_zootecnicos


def test_calcular_estados_zootecnicos_vaca_recien_parida():
    """Vaca con parto reciente: Vaca en ordeño, Vacía/Abierta con DEL y días abiertos."""
    f = {
        "sexo": "Hembra",
        "edad_dias": 1500,
        "edad_str": "4 años",
        "tag": "VACA_01",
        "lactancia": {"del_dias": 20, "estado": "En ordeño"},
        # Relativa a hoy: con una fecha fija la vaca deja de ser "recién
        # parida" al pasar los meses y el color cambia de gris a ámbar.
        "ultimo_parto": {"fecha": (date.today() - timedelta(days=20)).isoformat()},
        "servicios": [],
        "diagnosticos": [],
    }
    res = calcular_estados_zootecnicos(f)
    assert res["fisiologico"]["codigo"] == "VACA_ORDENO"
    assert "En Ordeño" in res["fisiologico"]["badge"]
    assert res["reproductivo"]["codigo"] == "VACIA_SIN_PALPAR"
    assert res["reproductivo"]["dias_abiertos"] is not None
    assert res["reproductivo"]["color"] == "gris"


def test_calcular_estados_zootecnicos_vaca_servida():
    """Vaca inseminada después de parir: Servida sin palpar."""
    f = {
        "sexo": "Hembra",
        "edad_dias": 1800,
        "tag": "VACA_02",
        "lactancia": {"del_dias": 60, "estado": "En ordeño"},
        "ultimo_parto": {"fecha": "2026-07-01"},
        "servicios": [
            {"fecha": "2026-08-10", "fep_calculada": "2027-05-17", "toro_pajilla": "TORO_TEST"}
        ],
        "diagnosticos": [],
    }
    res = calcular_estados_zootecnicos(f)
    assert res["reproductivo"]["codigo"] == "SERVIDA_SIN_PALPAR"
    assert res["reproductivo"]["color"] == "ambar"


def test_calcular_estados_zootecnicos_vaca_prenada():
    """Vaca con diagnóstico positivo en ciclo vigente."""
    f = {
        "sexo": "Hembra",
        "edad_dias": 2000,
        "tag": "VACA_03",
        "lactancia": {"del_dias": 120, "estado": "En ordeño"},
        "ultimo_parto": {"fecha": "2026-05-01"},
        "servicios": [
            {"fecha": "2026-06-15", "fep_calculada": "2027-03-22", "toro_pajilla": "TORO_TEST"}
        ],
        "diagnosticos": [
            {"fecha": "2026-08-01", "resultado": "PREÑADA", "dias_gestacion": 47}
        ],
    }
    res = calcular_estados_zootecnicos(f)
    assert res["reproductivo"]["codigo"] == "PREÑADA"
    assert res["reproductivo"]["color"] == "verde"


def test_prenada_sin_servicio_cuenta_dias_desde_la_palpacion():
    """Sin servicio anotado: días del palpador + los que han pasado desde la palpación."""
    hoy = date.today()
    f_palp = hoy - timedelta(days=30)
    f = {
        "sexo": "Hembra",
        "edad_dias": 2000,
        "tag": "VACA_04",
        "lactancia": None,
        "ultimo_parto": {"fecha": (hoy - timedelta(days=400)).isoformat()},
        "servicios": [],
        "diagnosticos": [
            {"fecha": f_palp.isoformat(), "resultado": "PREÑADA", "dias_gestacion": 90}
        ],
    }
    er = calcular_estados_zootecnicos(f)["reproductivo"]
    assert er["codigo"] == "PREÑADA"
    assert er["dias_gestacion"] == 120
    assert er["badge"] == "Preñada (120d)"
    assert er["fep"] == (hoy + timedelta(days=283 - 120)).isoformat()


def test_prenada_con_servicio_cuenta_desde_el_servicio():
    hoy = date.today()
    f = {
        "sexo": "Hembra",
        "edad_dias": 2000,
        "tag": "VACA_05",
        "lactancia": None,
        "ultimo_parto": {"fecha": (hoy - timedelta(days=400)).isoformat()},
        "servicios": [{"fecha": (hoy - timedelta(days=152)).isoformat()}],
        "diagnosticos": [
            {"fecha": (hoy - timedelta(days=100)).isoformat(), "resultado": "PREÑADA", "dias_gestacion": 50}
        ],
    }
    er = calcular_estados_zootecnicos(f)["reproductivo"]
    assert er["dias_gestacion"] == 152


def test_calcular_estados_zootecnicos_cria_ternero():
    """Macho menor a 1 año: Cría (Ternero)."""
    f = {
        "sexo": "Macho",
        "edad_dias": 30,
        "edad_str": "1 mes",
        "tag": "CRIA_M01",
    }
    res = calcular_estados_zootecnicos(f)
    assert res["fisiologico"]["codigo"] == "CRIA_MACHO"
    assert "Cría" in res["fisiologico"]["badge"]


def test_calcular_estados_zootecnicos_toro_reproductor():
    """Toro reproductor (código T01)."""
    f = {
        "sexo": "Macho",
        "edad_dias": 1500,
        "tag": "T01",
        "notas": "Toro reproductor de la finca",
    }
    res = calcular_estados_zootecnicos(f)
    assert res["fisiologico"]["codigo"] == "TORO"
    assert res["reproductivo"]["codigo"] == "TORO_REPRODUCTOR"


if __name__ == "__main__":
    test_calcular_estados_zootecnicos_vaca_recien_parida()
    test_calcular_estados_zootecnicos_vaca_servida()
    test_calcular_estados_zootecnicos_vaca_prenada()
    test_calcular_estados_zootecnicos_cria_ternero()
    test_calcular_estados_zootecnicos_toro_reproductor()
    print("ALL TESTS PASSED SUCCESSFULLY!")


def _vaca_seca(lactancia):
    return {
        "sexo": "Hembra", "edad_dias": 1390, "tag": "V075", "potrero": "OLEGARIO I",
        "lactancia": lactancia,
        "ultimo_parto": {"fecha": (date.today() - timedelta(days=162)).isoformat()},
        "servicios": [], "diagnosticos": [],
    }


def test_seca_calculada_sin_secado_lo_dice():
    """Sin secado anotado, 'Seca' es una suposición (un año de parida):
    la ficha no debe afirmar 'Vaca Seca' como si alguien la hubiera secado."""
    res = calcular_estados_zootecnicos(_vaca_seca(
        {"del_dias": 162, "estado": "Seca", "estado_confirmado": False, "motivo": "Fuera del lote de ordeño"}))
    fis = res["fisiologico"]
    assert fis["codigo"] == "VACA_SECA"
    assert fis["badge"] == "Seca (calculado)"
    assert "sin secado anotado" in fis["detalle"]


def test_seca_con_secado_anotado():
    res = calcular_estados_zootecnicos(_vaca_seca(
        {"del_dias": 162, "estado": "Seca", "estado_confirmado": True, "fecha_secado": "2026-12-01"}))
    assert res["fisiologico"]["badge"] == "Vaca Seca"
    assert "2026-12-01" in res["fisiologico"]["detalle"]



def test_seca_calculada_con_cria_sugiere_a_toda_leche():
    f = _vaca_seca({"del_dias": 162, "estado": "Seca", "estado_confirmado": False,
                    "motivo": "Fuera del lote de ordeño"})
    f["acciones_manga"] = {"secar": True, "destete": {"vaca": "V075", "cria": "V075-3"}}
    fis = calcular_estados_zootecnicos(f)["fisiologico"]
    assert fis["badge"] == "Seca (calculado)"
    assert "V075-3" in fis["detalle"] and "A toda leche" in fis["detalle"]


def test_vaca_a_toda_leche():
    f = _vaca_seca({"del_dias": 162, "estado": "En ordeño", "estado_confirmado": True, "en_pausa": True,
                    "pausa_fecha_inicio": "2026-12-27", "pausa_motivo": "Con la cría"})
    fis = calcular_estados_zootecnicos(f)["fisiologico"]
    assert fis["badge"] == "A toda leche"
    assert "2026-12-27" in fis["detalle"]


def test_hembra_de_mas_de_3_anos_sin_partos_es_novilla_no_seca():
    """N077: 3 años y nunca ha parido -> novilla de vientre, nunca 'Seca (calculado)'."""
    for edad in (1119, 2000, None):
        f = {
            "sexo": "Hembra",
            "edad_dias": edad,
            "edad_str": "3 años",
            "tag": "N077",
            "lactancia": {},
            "ultimo_parto": None,
            "partos": [],
            "servicios": [],
            "diagnosticos": [],
        }
        res = calcular_estados_zootecnicos(f)
        assert res["fisiologico"]["codigo"] == "NOVILLA_VIENTRE", edad
        assert "Seca" not in res["fisiologico"]["badge"]
